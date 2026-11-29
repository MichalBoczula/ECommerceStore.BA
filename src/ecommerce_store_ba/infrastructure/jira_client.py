from typing import cast
from uuid import uuid5

from httpx2 import AsyncClient, ConnectError, ConnectTimeout, PoolTimeout, RequestError, Response
from pydantic import BaseModel, Field, JsonValue, ValidationError

from ecommerce_store_ba.application.run_errors import JiraRejectedError, JiraUnavailableError
from ecommerce_store_ba.application.run_models import JiraContext, JiraReference, Run

type Node = dict[str, JsonValue]
type References = dict[str, tuple[int, str, str | None]]


class _IssueKey(BaseModel):
    key: str = Field(pattern=r"^[A-Z][A-Z0-9_]*-[0-9]+$")


class _IssueFields(BaseModel):
    summary: str
    description: Node | None = None
    updated: str


class _Issue(_IssueKey):
    fields: _IssueFields


class _Search(BaseModel):
    issues: list[_IssueKey]


class JiraClient:
    def __init__(self, client: AsyncClient, site_url: str, project: str, issue_type_id: str) -> None:
        self._client = client
        self._site_url = site_url.rstrip("/")
        self._project = project
        self._issue_type_id = issue_type_id

    async def context(self, key: str) -> JiraContext:
        self._check_project(key)
        response = await self._request("GET", f"issue/{key}", params={"fields": "summary,description,updated"})
        issue = _parse(response, _Issue)
        self._check_project(issue.key)
        return JiraContext(
            key=issue.key,
            url=self._browse(issue.key),
            summary=issue.fields.summary,
            description=issue.fields.description,
            updated=issue.fields.updated,
        )

    async def create_issue(self, run: Run) -> JiraReference:
        assert run.draft is not None
        response = await self._request(
            "POST",
            "issue",
            json={
                "fields": {
                    "project": {"key": self._project},
                    "issuetype": {"id": self._issue_type_id},
                    "summary": run.draft.process.title[:255],
                    "labels": [_marker(run)],
                    "description": _doc([_process_block(run)]),
                }
            },
        )
        return self._reference(_parse(response, _IssueKey).key)

    async def find_created_issue(self, run: Run) -> JiraReference | None:
        marker = _marker(run)
        response = await self._request(
            "POST",
            "search/jql",
            json={"jql": f'project = "{self._project}" AND labels = "{marker}"', "fields": ["key"], "maxResults": 2},
        )
        issues = _parse(response, _Search).issues
        if len(issues) > 1:
            raise JiraUnavailableError
        return self._reference(issues[0].key) if issues else None

    async def update_issue(self, key: str, run: Run) -> JiraReference:
        issue = await self.context(key)
        marker_block = _paragraph(f"BA process {_marker(run)}")
        description = issue.description or _doc([])
        original = description.get("content")
        if description.get("type") != "doc" or description.get("version") != 1 or not isinstance(original, list):
            raise JiraUnavailableError
        process = _process_block(run)
        managed = [block for block in original if _matches_process_block(block, marker_block)]
        if managed != [process]:
            content = [block for block in original if not _matches_process_block(block, marker_block)]
            await self._request(
                "PUT",
                f"issue/{issue.key}",
                json={"fields": {"description": {**description, "content": [*content, process]}}},
            )
        return self._reference(issue.key)

    def _check_project(self, key: str) -> None:
        if not key.startswith(f"{self._project}-"):
            raise JiraRejectedError

    def _browse(self, key: str) -> str:
        return f"{self._site_url}/browse/{key}"

    def _reference(self, key: str) -> JiraReference:
        if not key.startswith(f"{self._project}-"):
            raise JiraUnavailableError
        return JiraReference(key=key, url=self._browse(key))

    async def _request(
        self, method: str, path: str, *, json: Node | None = None, params: dict[str, str] | None = None
    ) -> Response:
        try:
            response = await self._client.request(method, path, json=json, params=params)
        except ConnectError, ConnectTimeout, PoolTimeout:
            raise JiraRejectedError from None
        except RequestError:
            raise JiraUnavailableError from None
        if response.status_code in {400, 401, 403, 404, 422, 429}:
            raise JiraRejectedError
        if not response.is_success:
            raise JiraUnavailableError
        return response


def _parse[T: BaseModel](response: Response, schema: type[T]) -> T:
    try:
        return schema.model_validate_json(response.content)
    except ValidationError:
        raise JiraUnavailableError from None


def _marker(run: Run) -> str:
    return f"ba-run-{uuid5(run.session_id, str(run.id)).hex}"


def _doc(blocks: list[Node]) -> Node:
    return {"type": "doc", "version": 1, "content": cast(list[JsonValue], blocks)}


def _text(value: str, url: str | None = None) -> Node:
    text: Node = {"type": "text", "text": value}
    if url is not None and url.startswith("https://"):
        text["marks"] = [{"type": "link", "attrs": {"href": url}}]
    return text


def _paragraph(value: str | None = None, url: str | None = None, *, citations: list[Node] | None = None) -> Node:
    content: list[JsonValue] = [_text(value, url)] if value is not None else []
    if citations:
        if content:
            content.append(_text(" "))
        content.extend(citations)
    return {"type": "paragraph", "content": content}


def _heading(value: str) -> Node:
    return {"type": "heading", "attrs": {"level": 3}, "content": [_text(value)]}


def _citations(source_ids: list[str], references: References) -> list[Node]:
    content: list[Node] = []
    for source_id in dict.fromkeys(source_ids):
        number, _, url = references[source_id]
        if content:
            content.append(_text(" "))
        content.append(_text(f"[{number}]", url))
    return content


def _table_row(cells: list[Node], *, header: bool = False) -> Node:
    cell_type = "tableHeader" if header else "tableCell"
    return {"type": "tableRow", "content": [{"type": cell_type, "content": [cell]} for cell in cells]}


def _matches_process_block(node: JsonValue, marker: Node) -> bool:
    if not isinstance(node, dict) or node.get("type") not in ("panel", "expand"):
        return False
    content = node.get("content")
    return isinstance(content, list) and bool(content) and content[0 if node["type"] == "panel" else -1] == marker


def _process_block(run: Run) -> Node:
    assert run.draft is not None and run.figjam_url is not None
    draft = run.draft
    process = draft.process
    sources = [(source.id, source.title, source.url) for source in draft.sources]
    if issue := draft.jira_context:
        sources.append((issue.source_id, f"Jira {issue.key} · {issue.summary}", issue.url))
    references = {source_id: (index, title, url) for index, (source_id, title, url) in enumerate(sources, 1)}
    content: list[Node] = [
        _heading("Endpoint"),
        _paragraph(f"{run.request.service.capitalize()} API · {run.request.method} {run.request.path}"),
        _heading("Flow description"),
    ]
    if process.description is not None:
        content.extend(
            _paragraph(item.text, citations=_citations(item.source_ids, references)) for item in process.description
        )
    else:
        actors = {actor.id: actor.name for actor in process.actors}
        content.extend(
            _paragraph(f"{actors[step.actor_id]} · {step.label}", citations=_citations(step.source_ids, references))
            for step in process.steps
        )
    content.extend(
        [
            _heading("Process diagram"),
            _paragraph("Editable process in FigJam", run.figjam_url),
        ]
    )
    if process.validation_rules:
        headers = ("Action type", "Field", "Rule", "On failure", "Evidence", "Source")
        rows = [_table_row([_paragraph(label) for label in headers], header=True)]
        for rule in process.validation_rules:
            rows.append(
                _table_row(
                    [
                        _paragraph("Validation"),
                        _paragraph(rule.field),
                        _paragraph(rule.rule),
                        _paragraph(rule.on_failure or "Open question"),
                        _paragraph("Verified by BDD" if rule.evidence == "verified_by_bdd" else "Documented"),
                        _paragraph(citations=_citations(rule.source_ids, references)),
                    ]
                )
            )
        content.extend([_heading("Validation rules"), {"type": "table", "content": cast(list[JsonValue], rows)}])

    content.append(_heading("LiveDocs references"))
    content.extend(_paragraph(f"[{number}] {title}", url) for number, title, url in references.values())
    if process.acceptance_criteria:
        content.append(_heading("Acceptance criteria"))
    for criterion in process.acceptance_criteria:
        content.append(
            _paragraph(
                f"{criterion.title} — Given {criterion.given} · When {criterion.when} · Then {criterion.then}",
                citations=_citations(criterion.source_ids, references),
            )
        )
    questions = [
        *process.open_questions,
        *draft.limitations,
        *(f"Missing evidence for {kind}" for kind in draft.missing_evidence),
    ]
    if questions:
        content.append(_heading("Open questions and evidence gaps"))
        content.extend(_paragraph(question) for question in questions if question.strip())
    content.extend([_paragraph(f"LiveDocs snapshot {draft.snapshot_id}"), _paragraph(f"BA process {_marker(run)}")])
    return {"type": "expand", "attrs": {"title": process.title[:255]}, "content": cast(list[JsonValue], content)}
