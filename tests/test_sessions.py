from asyncio import run
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from json import dumps, loads
from os import getenv
from uuid import UUID, uuid4, uuid5
from xml.etree.ElementTree import fromstring

import pytest
from fastapi.testclient import TestClient
from httpx2 import AsyncClient, MockTransport, Request, Response
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from pydantic import AnyHttpUrl, JsonValue, SecretStr
from pymongo import MongoClient

from ecommerce_store_ba.api.app import create_app
from ecommerce_store_ba.application.knowledge import EvidenceBundle
from ecommerce_store_ba.application.run_errors import JiraUnavailableError, RunBusyError
from ecommerce_store_ba.application.run_models import AgentReceipt, JiraContext, JiraReference, Run
from ecommerce_store_ba.application.session_service import canonical_json
from ecommerce_store_ba.domain.process import AcceptanceCriterion, Actor, ProcessDraft, Step, Transition
from ecommerce_store_ba.domain.session import Exchange, Session
from ecommerce_store_ba.infrastructure.foundry_client import FoundryProcessAgent
from ecommerce_store_ba.infrastructure.jira_client import JiraClient, Node
from ecommerce_store_ba.infrastructure.settings import ProcessAgentMode, Settings


class MemoryRepository:
    def __init__(self) -> None:
        self.sessions: dict[UUID, Session] = {}
        self.exchanges: dict[tuple[UUID, UUID], Exchange] = {}

    async def add_session(self, session: Session) -> None:
        self.sessions[session.id] = session

    async def get_session(self, session_id: UUID) -> Session | None:
        return self.sessions.get(session_id)

    async def pin_snapshot(self, session_id: UUID, snapshot_id: str) -> None:
        session = self.sessions.get(session_id)
        if session is not None and session.snapshot_id is None:
            self.sessions[session_id] = replace(session, snapshot_id=snapshot_id)

    async def get_exchange(self, session_id: UUID, exchange_id: UUID) -> Exchange | None:
        return self.exchanges.get((session_id, exchange_id))

    async def store_exchange(self, exchange: Exchange) -> Exchange:
        return self.exchanges.setdefault((exchange.session_id, exchange.id), exchange)


def _exercise_session(client: TestClient) -> tuple[str, str, dict[str, str]]:
    headers = {"X-Api-Key": "test-only-key"}
    assert client.get("/health/live").status_code == 200
    assert client.get("/health/ready").status_code == 200
    assert client.post("/api/v1/sessions", json={"operation": "model-flow"}).status_code == 401
    invalid = client.post("/api/v1/sessions", json={"operation": "invalid"}, headers=headers)
    assert invalid.status_code == 400
    assert invalid.headers["content-type"] == "application/problem+json"
    assert invalid.json()["traceId"] == invalid.headers["x-trace-id"]
    created = client.post(
        "/api/v1/sessions",
        json={"operation": "model-flow", "jiraIssueKey": "STORE-12", "snapshotId": "snapshot-1"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    session_url = f"/api/v1/sessions/{created.json()['id']}"
    assert client.get(session_url, headers=headers).json() == created.json()
    exchange_url = f"{session_url}/exchanges/{uuid4()}"
    assert client.get(exchange_url, headers=headers).status_code == 404
    capture = {
        "source": "agent",
        "request": {"$key.with.dots": "test prompt", "context": ["doc-1"]},
        "response": {"answer": "test answer"},
        "model": "synthetic-test-model",
    }
    recorded = client.put(exchange_url, json=capture, headers=headers)
    assert recorded.status_code == 200, recorded.text
    assert recorded.json()["request"] == capture["request"]
    assert recorded.json()["response"] == capture["response"]
    assert client.put(exchange_url, json=capture, headers=headers).json() == recorded.json()
    changed = client.put(exchange_url, json={**capture, "response": {"answer": "changed"}}, headers=headers)
    assert changed.status_code == 409
    assert client.get(exchange_url, headers=headers).json() == recorded.json()
    oversized = client.put(
        f"{session_url}/exchanges/{uuid4()}",
        json={**capture, "response": "x" * (256 * 1024)},
        headers=headers,
    )
    assert oversized.status_code == 413
    unknown_session_url = f"/api/v1/sessions/{uuid4()}/exchanges/{uuid4()}"
    assert client.put(unknown_session_url, json=capture, headers=headers).status_code == 404
    return session_url, exchange_url, headers


def test_session_and_immutable_capture() -> None:
    app = create_app(Settings(api_key=SecretStr("test-only-key")), MemoryRepository())
    with TestClient(app) as client:
        _exercise_session(client)
        schema = client.get("/openapi.json").json()
        operation = schema["paths"]["/api/v1/sessions"]["post"]
        assert "422" not in operation["responses"]
        assert operation["responses"]["400"]["content"]["application/problem+json"]["schema"] == {
            "$ref": "#/components/schemas/ProblemDetails"
        }
        assert operation["security"]


SNAPSHOT_ID = "v1-test"
REQUEST = {"service": "products", "method": "POST", "path": "/mobile-phones"}
HEADERS = {"X-Api-Key": "test-only-key"}
ALLURE_URL = "https://docs.example.test/livedoc/v1/products/allure/#behaviors"


def knowledge_settings(**changes: object) -> Settings:
    return Settings.model_validate(
        {
            "api_key": SecretStr("test-only-key"),
            "knowledge_api_url": AnyHttpUrl("https://knowledge.example.test"),
            "knowledge_api_key": SecretStr("upstream-test-key"),
            **changes,
        }
    )


def _source(source_id: str, url: str) -> dict[str, JsonValue]:
    return {
        "id": source_id,
        "title": source_id,
        "snapshotId": SNAPSHOT_ID,
        "service": "products",
        "commitSha": "a" * 40,
        "bundleSha256": "b" * 64,
        "path": f"products/{source_id}.json",
        "url": url,
    }


def knowledge_response(request: Request) -> Response:
    assert request.headers["X-Api-Key"] == "upstream-test-key"
    if request.url.path == "/api/v1/catalog":
        assert request.method == "GET"
        return Response(
            200,
            json={
                "snapshots": [
                    {"id": "demo-v1", "isDemo": True, "services": ["products"]},
                    {"id": SNAPSHOT_ID, "isDemo": False, "services": ["products"]},
                ]
            },
        )
    assert (request.method, request.url.path) == ("POST", "/api/v1/query")
    query = loads(request.content)
    assert query["service"] == "products"
    assert query["snapshotId"] == SNAPSHOT_ID
    contract: dict[str, JsonValue] = {
        "type": "api_contract",
        "title": "Create a mobile phone",
        "method": "POST",
        "path": "/mobile-phones",
        "operationId": "CreateMobilePhone",
        "mediaType": "application/json",
        "requestSchema": {
            "required": ["commonDescription"],
            "type": "object",
            "properties": {"commonDescription": {"type": "object", "required": ["name"]}},
        },
        "referenceSchemas": {},
        "exampleRequest": {"commonDescription": {"name": "Example Phone"}},
        "exampleOrigin": "openapi",
        "exampleSchemaValid": True,
        "sourceIds": ["contract"],
    }
    sources = [_source("contract", "https://docs.example.test/livedoc/v1/products/openapi.json")]
    if query["question"] == "POST /mobile-phones contract and validation":
        section: dict[str, JsonValue] = {
            "type": "validation",
            "title": "Validation",
            "sourceIds": ["policy"],
            "rules": [
                {"field": "MobilePhone", "description": "Name cannot be null or whitespace.", "sourceIds": ["policy"]}
            ],
        }
        sources.append(_source("policy", "https://docs.example.test/livedoc/v1/products/validation.json"))
        request_id = "contract-request"
    else:
        assert query["question"] == "POST /mobile-phones"
        section = {
            "type": "scenario",
            "title": "Creating a phone stores an active catalogue entry and its first history snapshot",
            "content": dumps(
                {
                    "name": "Creating a phone stores an active catalogue entry and its first history snapshot",
                    "status": "passed",
                    "steps": [
                        {"name": "Given I have valid mobile phone details", "status": "passed"},
                        {"name": "When I submit the create mobile phone request", "status": "passed"},
                        {"name": "Then the mobile phone is created successfully", "status": "passed"},
                    ],
                }
            ),
            "executionStatus": "passed",
            "sourceIds": ["scenario"],
        }
        sources.append({**_source("scenario", ALLURE_URL), "path": "allure-results/synthetic-result.json"})
        request_id = "scenario-request"
    return Response(
        200,
        json={
            "requestId": request_id,
            "snapshotId": SNAPSHOT_ID,
            "service": "products",
            "isDemo": False,
            "sections": [contract, section],
            "sources": sources,
            "limitations": [],
        },
    )


def resolve_evidence(client: TestClient) -> tuple[str, UUID, Response]:
    session = client.post("/api/v1/sessions", json={"operation": "model-flow"}, headers=HEADERS)
    assert session.status_code == 201
    session_url = f"/api/v1/sessions/{session.json()['id']}"
    exchange_id = uuid4()
    resolved = client.put(f"{session_url}/evidence/{exchange_id}", json=REQUEST, headers=HEADERS)
    return session_url, exchange_id, resolved


def test_resolve_evidence_pins_snapshot_and_replays_the_capture() -> None:
    calls: list[str] = []

    def upstream(request: Request) -> Response:
        calls.append(request.url.path)
        return knowledge_response(request)

    app = create_app(knowledge_settings(), MemoryRepository(), knowledge_transport=MockTransport(upstream))
    with TestClient(app) as client:
        session_url, exchange_id, resolved = resolve_evidence(client)
        assert resolved.status_code == 200, resolved.text
        result = resolved.json()
        evidence = result["response"]
        assert result["source"] == "rag"
        assert evidence["snapshotId"] == SNAPSHOT_ID
        assert evidence["contract"]["operationId"] == "CreateMobilePhone"
        assert evidence["validationRules"][0]["description"] == "Name cannot be null or whitespace."
        assert evidence["scenarios"][0]["executionStatus"] == "passed"
        assert any(source["url"] == ALLURE_URL for source in evidence["sources"])
        assert evidence["missingEvidence"] == []
        assert client.get(session_url, headers=HEADERS).json()["snapshotId"] == SNAPSHOT_ID
        assert client.get(f"{session_url}/exchanges/{exchange_id}", headers=HEADERS).json() == result
        url = f"{session_url}/evidence/{exchange_id}"
        assert client.put(url, json=REQUEST, headers=HEADERS).json() == result
        assert client.put(url, json={**REQUEST, "method": "GET"}, headers=HEADERS).status_code == 409
        assert calls == ["/api/v1/catalog", "/api/v1/query", "/api/v1/query"]


@pytest.mark.parametrize("failure", ["different_scope", "unknown_source", "mixed_operations", "unrelated_operation"])
def test_evidence_with_a_mismatched_contract_or_provenance(failure: str) -> None:
    def upstream(request: Request) -> Response:
        original = knowledge_response(request)
        if request.method == "GET":
            return original
        answer = original.json()
        if failure == "different_scope":
            answer["snapshotId"] = "another-snapshot"
        elif failure == "mixed_operations":
            answer["sections"].append({**answer["sections"][0], "path": "/another-operation", "operationId": "Other"})
        elif failure == "unknown_source":
            answer["sections"][0]["sourceIds"] = ["unknown"]
        else:
            answer["sections"][0]["path"] = "/another-operation"
        return Response(200, json=answer)

    app = create_app(knowledge_settings(), MemoryRepository(), knowledge_transport=MockTransport(upstream))
    with TestClient(app) as client:
        session_url, exchange_id, resolved = resolve_evidence(client)
        exchange = client.get(f"{session_url}/exchanges/{exchange_id}", headers=HEADERS)
        if failure == "unrelated_operation":
            assert resolved.status_code == 200, resolved.text
            evidence = resolved.json()["response"]
            assert evidence["missingEvidence"] == ["api_contract", "scenario", "validation"]
            assert evidence["sources"] == []
            assert exchange.json() == resolved.json()
        else:
            assert resolved.status_code == 502, resolved.text
            assert resolved.json()["code"] == "knowledge_invalid_response"
            assert exchange.status_code == 404


def test_inactive_pinned_snapshot_is_not_replaced() -> None:
    app = create_app(knowledge_settings(), MemoryRepository(), knowledge_transport=MockTransport(knowledge_response))
    with TestClient(app) as client:
        session = client.post(
            "/api/v1/sessions", json={"operation": "model-flow", "snapshotId": "old-snapshot"}, headers=HEADERS
        )
        url = f"/api/v1/sessions/{session.json()['id']}"
        failure = client.put(f"{url}/evidence/{uuid4()}", json=REQUEST, headers=HEADERS)
        assert failure.status_code == 409
        assert failure.json()["code"] == "knowledge_snapshot_unavailable"
        assert client.get(url, headers=HEADERS).json()["snapshotId"] == "old-snapshot"


class MemoryRuns:
    def __init__(self) -> None:
        self.runs: dict[tuple[UUID, UUID], Run] = {}
        self.leases: dict[tuple[UUID, UUID], UUID] = {}
        self.jira_leases: dict[str, UUID] = {}

    async def put(self, run: Run) -> Run:
        return self.runs.setdefault((run.session_id, run.id), run)

    async def get(self, session_id: UUID, run_id: UUID) -> Run | None:
        return self.runs.get((session_id, run_id))

    async def claim(self, session_id: UUID, run_id: UUID, token: UUID, now: datetime, until: datetime) -> Run | None:
        key = session_id, run_id
        if key in self.leases:
            return None
        self.leases[key] = token
        return self.runs[key]

    async def save(self, run: Run, token: UUID) -> None:
        key = run.session_id, run.id
        if self.leases.get(key) != token:
            raise RunBusyError
        self.runs[key] = run

    async def release(self, session_id: UUID, run_id: UUID, token: UUID) -> None:
        if self.leases.get((session_id, run_id)) == token:
            del self.leases[session_id, run_id]

    async def claim_jira_issue(self, key: str, token: UUID, now: datetime, until: datetime) -> bool:
        return self.jira_leases.setdefault(key, token) == token

    async def release_jira_issue(self, key: str, token: UUID) -> None:
        if self.jira_leases.get(key) == token:
            del self.jira_leases[key]


class ProcessFixture:
    def __init__(self, *, source_id: str = "contract") -> None:
        self.calls = 0
        self.source_id = source_id

    async def draft(
        self, evidence: EvidenceBundle, jira: JiraContext | None, *, run_id: UUID | None = None
    ) -> tuple[ProcessDraft, AgentReceipt]:
        self.calls += 1
        assert evidence.snapshot_id == SNAPSHOT_ID
        source_ids = [self.source_id]
        process = ProcessDraft(
            title="Create mobile phone",
            actors=[Actor(id="catalog", name="Products Catalog")],
            steps=[
                Step(id="start", actor_id="catalog", kind="start", label="Receive request", source_ids=source_ids),
                Step(id="check", actor_id="catalog", kind="decision", label="Valid request?", source_ids=["policy"]),
                Step(id="saved", actor_id="catalog", kind="end", label="Phone created", source_ids=["scenario"]),
                Step(id="reject", actor_id="catalog", kind="end", label="Reject request", source_ids=["policy"]),
            ],
            transitions=[
                Transition(from_id="start", to_id="check", kind="main", condition="", source_ids=source_ids),
                Transition(from_id="check", to_id="saved", kind="main", condition="Valid", source_ids=["scenario"]),
                Transition(
                    from_id="check", to_id="reject", kind="exception", condition="Invalid", source_ids=["policy"]
                ),
            ],
            acceptance_criteria=[
                AcceptanceCriterion(
                    title="A valid phone is registered",
                    given="Valid input",
                    when="The phone is submitted",
                    then="It is created",
                    source_ids=["scenario"],
                )
            ],
            open_questions=[],
        )
        return process, AgentReceipt(name="ba", version="1", response_id="resp-1", model="gpt-6-luna")


class DocumentedProcessFixture(ProcessFixture):
    async def draft(
        self, evidence: EvidenceBundle, jira: JiraContext | None, *, run_id: UUID | None = None
    ) -> tuple[ProcessDraft, AgentReceipt]:
        process, receipt = await super().draft(evidence, jira, run_id=run_id)
        steps = [
            {**step.model_dump(), "action_type": action}
            for step, action in zip(process.steps, ("request", "validation", "response", "response"), strict=True)
        ]
        documented = ProcessDraft.model_validate(
            {
                **process.model_dump(),
                "steps": steps,
                "description": [{"text": "A valid request creates a phone.", "sourceIds": ["scenario"]}],
                "validation_rules": [
                    {
                        "stepId": "check",
                        "field": "commonDescription.name",
                        "rule": "Must contain non-whitespace text",
                        "onFailure": None,
                        "evidence": "documented",
                        "sourceIds": ["policy"],
                    }
                ],
            }
        )
        return documented, receipt


def test_jira_renders_documented_draft_and_replaces_only_the_owned_block() -> None:
    app = create_app(
        knowledge_settings(),
        MemoryRepository(),
        knowledge_transport=MockTransport(knowledge_response),
        run_repository=MemoryRuns(),
        agent=DocumentedProcessFixture(),
    )
    with TestClient(app) as client:
        session_url, evidence_id, _ = resolve_evidence(client)
        prepared = client.put(
            f"{session_url}/runs/{uuid4()}",
            json={**REQUEST, "evidenceExchangeId": str(evidence_id)},
            headers=HEADERS,
        )
        assert prepared.status_code == 200
    data = prepared.json()
    data.pop("draftSha256")
    data.pop("status")
    data["figjamUrl"] = "https://www.figma.com/board/BA123/Create-mobile-phone"
    draft_run = Run.model_validate(data)
    manual: Node = {"type": "paragraph", "content": [{"type": "text", "text": "Manual Jira notes"}]}
    marker = f"BA process ba-run-{uuid5(draft_run.session_id, str(draft_run.id)).hex}"
    legacy: Node = {
        "type": "panel",
        "attrs": {"panelType": "info"},
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": marker}]}],
    }
    description: Node = {"type": "doc", "version": 1, "content": [manual, legacy]}
    writes: list[Node] = []

    def upstream(request: Request) -> Response:
        nonlocal description
        if request.method == "GET":
            return Response(
                200,
                json={
                    "key": "STORE-12",
                    "fields": {
                        "summary": "Existing issue",
                        "updated": "today",
                        "description": description,
                    },
                },
            )
        assert request.method == "PUT"
        description = loads(request.content)["fields"]["description"]
        writes.append(description)
        return Response(204)

    async def publish() -> None:
        async with AsyncClient(base_url="https://jira.example.test/", transport=MockTransport(upstream)) as client:
            jira = JiraClient(client, "https://jira.example.test", "STORE", "10008")
            await jira.update_issue("STORE-12", draft_run)
            await jira.update_issue("STORE-12", draft_run)

    run(publish())
    (written,) = writes
    blocks = written["content"]
    assert isinstance(blocks, list) and len(blocks) == 2 and blocks[0] == manual
    section = blocks[1]
    assert isinstance(section, dict) and section["type"] == "expand"
    content = section["content"]
    assert isinstance(content, list)
    table = next(node for node in content if isinstance(node, dict) and node["type"] == "table")
    rendered = dumps(section)
    assert "A valid request creates a phone." in rendered and "POST /mobile-phones" in rendered
    assert draft_run.figjam_url is not None and draft_run.figjam_url in rendered and ALLURE_URL in rendered
    assert "commonDescription.name" in dumps(table) and "Open question" in dumps(table)


class JiraCreateThenLoseResponse:
    def __init__(self) -> None:
        self.creates = 0
        self.issue: JiraReference | None = None

    async def context(self, key: str) -> JiraContext:
        raise AssertionError("Expected publication to a new issue")

    async def find_created_issue(self, run: Run) -> JiraReference | None:
        return self.issue

    async def create_issue(self, run: Run) -> JiraReference:
        self.creates += 1
        assert run.figjam_url == "https://www.figma.com/board/BA123/Create-mobile-phone"
        self.issue = JiraReference(key="STORE-100", url="https://jira.example.test/browse/STORE-100")
        raise JiraUnavailableError

    async def update_issue(self, key: str, run: Run) -> JiraReference:
        raise AssertionError("Expected publication to a new issue")


def test_foundry_agent_uses_explicit_messages_and_validates_json_output() -> None:
    async def exercise() -> None:
        evidence = EvidenceBundle(
            service="products",
            snapshot_id=SNAPSHOT_ID,
            contract=None,
            scenarios=[],
            validation_rules=[],
            sources=[],
            missing_evidence=[],
            limitations=[],
            knowledge_request_ids=[],
        )
        expected, receipt = await ProcessFixture().draft(evidence, None)

        def upstream(request: Request) -> Response:
            body = loads(request.content)
            assert request.url.path == "/api/projects/store/openai/v1/responses"
            assert not request.url.query
            assert body["agent_reference"] == {"type": "agent_reference", "name": "ba", "version": "1"}
            assert "text" not in body
            developer, user = body["input"]
            assert developer["type"] == user["type"] == "message"
            assert (developer["role"], user["role"]) == ("developer", "user")
            assert loads(developer["content"].split("\n", 1)[1]) == ProcessDraft.model_json_schema(by_alias=True)
            assert loads(user["content"]) == {
                "knowledgeEvidence": evidence.model_dump(by_alias=True),
                "jiraRequirements": None,
            }
            return Response(
                200,
                json={
                    "id": receipt.response_id,
                    "model": receipt.model,
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": expected.model_dump_json(by_alias=True)}],
                        }
                    ],
                },
            )

        async with AsyncClient(
            base_url="https://foundry.test/api/projects/store/", transport=MockTransport(upstream)
        ) as client:
            agent = FoundryProcessAgent(client, lambda: "token", "ba", "1", 6000)
            assert await agent.draft(evidence, None) == (expected, receipt)

    run(exercise())


@pytest.mark.parametrize(
    ("response_status", "model_state", "agent_code", "expected_status", "problem_code"),
    [
        (200, "completed", None, 200, None),
        (200, "incomplete", None, 502, "agent_invalid_response"),
        (200, "failed", "invalid_schema", 502, "agent_invalid_response"),
        (200, "failed", "model_timeout", 504, "agent_timeout"),
        (403, "failed", None, 503, "agent_unavailable"),
    ],
)
@pytest.mark.parametrize("mode", ["hosted", "container_app"])
def test_responses_agent_uses_configured_endpoint_and_correlates_run(
    response_status: int,
    model_state: str,
    agent_code: str | None,
    expected_status: int,
    problem_code: str | None,
    mode: ProcessAgentMode,
) -> None:
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    parent_id = "00f067aa0ba902b7"
    execution_id = uuid4()
    expected: ProcessDraft | None = None
    captured_traceparents: list[str] = []

    def upstream(request: Request) -> Response:
        assert expected is not None
        if mode == "hosted":
            assert request.url.path == "/api/projects/store/agents/ba-agent/endpoint/protocols/openai/responses"
            assert str(request.url.params) == "api-version=v1"
            assert request.headers["Authorization"] == "Bearer test-token"
            assert request.headers["x-agent-version-override"] == "2"
        else:
            assert request.url.host == "ca-ecommercestore-ba-agent-dev"
            assert request.url.path == "/responses"
            assert not request.url.params
            assert "Authorization" not in request.headers
            assert "x-agent-version-override" not in request.headers
        assert request.headers["x-client-run-id"] == str(execution_id)
        captured_traceparents.append(request.headers["traceparent"])
        body = loads(request.content)
        assert set(body) == {"input", "store", "stream"}
        assert body["store"] is body["stream"] is False
        assert loads(body["input"])["knowledgeEvidence"]["snapshotId"] == SNAPSHOT_ID
        return Response(
            response_status,
            headers={"x-ms-request-id": "test-provider-request"},
            json={
                "id": "resp-hosted",
                "model": "gpt-6-luna",
                "status": model_state,
                "metadata": {
                    "ba_error_code": agent_code,
                    **(
                        {
                            "ba_validation_kind": "literal_error",
                            "ba_validation_path": "steps.0.kind",
                            "ba_validation_count": "2",
                        }
                        if mode == "hosted"
                        else {}
                    ),
                }
                if agent_code
                else None,
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": expected.model_dump_json(by_alias=True)}],
                    }
                ],
            },
        )

    provider = TracerProvider(shutdown_on_exit=False)
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    origin = (
        "https://foundry.test/api/projects/store/" if mode == "hosted" else "http://ca-ecommercestore-ba-agent-dev/"
    )
    transport = AsyncClient(base_url=origin, transport=MockTransport(upstream))
    agent = FoundryProcessAgent(
        transport,
        (lambda: "test-token") if mode == "hosted" else None,
        "ba-agent",
        "2",
        6000,
        mode=mode,
        tracer=provider.get_tracer("ba-test"),
    )
    app = create_app(
        knowledge_settings(),
        MemoryRepository(),
        knowledge_transport=MockTransport(knowledge_response),
        run_repository=MemoryRuns(),
        agent=agent,
    )
    try:
        with TestClient(app) as client:
            session, evidence_id, resolved = resolve_evidence(client)
            evidence = EvidenceBundle.model_validate(resolved.json()["response"])
            expected, _ = run(DocumentedProcessFixture().draft(evidence, None))
            response = client.put(
                f"{session}/runs/{execution_id}",
                json={**REQUEST, "evidenceExchangeId": str(evidence_id)},
                headers={**HEADERS, "traceparent": f"00-{trace_id}-{parent_id}-01"},
            )
    finally:
        run(transport.aclose())
        provider.shutdown()

    assert response.status_code == expected_status, response.text
    if expected_status == 200:
        assert response.json()["draft"]["agent"]["version"] == "2"
        assert response.json()["draft"]["process"]["validationRules"][0]["stepId"] == "check"
    else:
        assert response.json()["code"] == problem_code

    (span,) = exporter.get_finished_spans()
    expected_span = "ba.hosted_agent" if mode == "hosted" else "ba.container_app_agent"
    assert span.name == expected_span and span.kind == SpanKind.CLIENT
    assert span.context is not None and span.parent is not None
    assert span.context.trace_id == int(trace_id, 16) and span.parent.span_id == int(parent_id, 16)
    assert captured_traceparents == [f"00-{trace_id}-{span.context.span_id:016x}-01"]
    assert span.attributes and span.attributes["ba.run_id"] == str(execution_id)
    assert span.attributes["ba.provider_request_id"] == "test-provider-request"
    assert span.attributes["http.response.status_code"] == response_status
    assert span.attributes.get("ba.error_code") == agent_code
    if mode == "hosted" and agent_code == "invalid_schema":
        assert span.attributes["ba.validation.kind"] == "literal_error"
        assert span.attributes["ba.validation.path"] == "steps.0.kind"
        assert span.attributes["ba.validation.count"] == 2
        assert "steps.0.kind" not in response.text
    else:
        assert "ba.validation.kind" not in span.attributes
    assert span.status.status_code == (StatusCode.OK if expected_status == 200 else StatusCode.ERROR)
    assert "commonDescription" not in str(span.attributes) and not span.events


def _exercise_run(client: TestClient) -> str:
    session_url, evidence_id, evidence = resolve_evidence(client)
    assert evidence.status_code == 200, evidence.text
    run_url = f"{session_url}/runs/{uuid4()}"
    request = {**REQUEST, "evidenceExchangeId": str(evidence_id)}
    prepared = client.put(run_url, json=request, headers=HEADERS)
    assert prepared.status_code == 200, prepared.text
    draft = prepared.json()
    assert draft["draft"]["evidenceExchangeId"] == str(evidence_id)
    assert draft["draft"]["process"]["steps"][1]["sourceIds"] == ["policy"]
    legacy = draft["draft"]
    assert "description" not in legacy["process"] and "validationRules" not in legacy["process"]
    assert all("actionType" not in step for step in legacy["process"]["steps"])
    assert draft["draftSha256"] == sha256(canonical_json(legacy).encode()).hexdigest()
    assert client.put(run_url, json=request, headers=HEADERS).json() == draft
    assert client.get(f"{run_url}/handoff", headers=HEADERS).status_code == 409
    bpmn = client.get(f"{run_url}/artifacts/process.bpmn", headers=HEADERS)
    assert bpmn.status_code == 200
    xml = fromstring(bpmn.content)
    assert len(xml.findall(".//{*}exclusiveGateway")) == 1
    assert len(xml.findall(".//{*}BPMNEdge")) == 3
    exported = client.get(f"{run_url}/artifacts/evidence.json", headers=HEADERS)
    assert exported.status_code == 200
    assert exported.headers["Content-Disposition"] == 'attachment; filename="evidence.json"'
    assert exported.json() == evidence.json()["response"]
    approval = {"draftSha256": draft["draftSha256"]}
    claim = client.post(f"{run_url}/figjam", json=approval, headers=HEADERS)
    assert claim.json()["claimed"] is True
    assert '-.->|"Invalid"|' in claim.json()["arguments"]["mermaidSyntax"]
    assert client.post(f"{run_url}/figjam", json=approval, headers=HEADERS).json()["claimed"] is False
    publication = {**approval, "figjamUrl": "https://www.figma.com/board/BA123/Create-mobile-phone"}
    assert (
        client.put(f"{run_url}/publication", json={**publication, "draftSha256": "0" * 64}, headers=HEADERS).status_code
        == 409
    )
    assert client.put(f"{run_url}/publication", json=publication, headers=HEADERS).status_code == 503
    assert client.get(run_url, headers=HEADERS).json()["status"] == "jira_pending"
    result = client.put(f"{run_url}/publication", json=publication, headers=HEADERS)
    assert result.status_code == 200, result.text
    assert result.json()["jiraIssue"]["key"] == "STORE-100"
    assert client.put(f"{run_url}/publication", json=publication, headers=HEADERS).json() == result.json()
    assert client.get(f"{run_url}/handoff", headers=HEADERS).json() == result.json()
    return run_url


def test_run_reuses_evidence_and_recovers_jira_without_a_second_create() -> None:
    agent = ProcessFixture()
    jira = JiraCreateThenLoseResponse()
    app = create_app(
        knowledge_settings(),
        MemoryRepository(),
        knowledge_transport=MockTransport(knowledge_response),
        run_repository=MemoryRuns(),
        agent=agent,
        jira=jira,
    )
    with TestClient(app) as client:
        _exercise_run(client)
    assert agent.calls == jira.creates == 1


def test_run_rejects_agent_citations_outside_the_evidence() -> None:
    app = create_app(
        knowledge_settings(),
        MemoryRepository(),
        knowledge_transport=MockTransport(knowledge_response),
        run_repository=MemoryRuns(),
        agent=ProcessFixture(source_id="made-up-source"),
    )
    with TestClient(app) as client:
        session = client.post("/api/v1/sessions", json={"operation": "model-flow"}, headers=HEADERS)
        url = f"/api/v1/sessions/{session.json()['id']}/runs/{uuid4()}"
        response = client.put(url, json=REQUEST, headers=HEADERS)
        assert response.status_code == 502, response.text
        assert response.json()["code"] == "agent_invalid_response"
        assert client.get(url, headers=HEADERS).json()["draft"] is None


@pytest.mark.skipif(not getenv("TEST_MONGODB_URI"), reason="Set TEST_MONGODB_URI to run real MongoDB checks")
def test_mongodb_persists_capture_across_restarts() -> None:
    uri = getenv("TEST_MONGODB_URI", "")
    database = f"test_ba_{uuid4().hex}"
    settings = knowledge_settings(mongodb_uri=SecretStr(uri), mongodb_database=database)
    try:
        with TestClient(
            create_app(
                settings,
                knowledge_transport=MockTransport(knowledge_response),
                agent=ProcessFixture(),
                jira=JiraCreateThenLoseResponse(),
            )
        ) as client:
            session_url, exchange_url, headers = _exercise_session(client)
            captured = client.get(exchange_url, headers=headers).json()
            evidence_session, evidence_id, evidence = resolve_evidence(client)
            assert evidence.status_code == 200, evidence.text
            evidence_json = evidence.json()
            run_url = _exercise_run(client)
            run_json = client.get(f"{run_url}/handoff", headers=HEADERS).json()
        with TestClient(create_app(settings)) as client:
            assert client.get(session_url, headers=headers).json()["jiraIssueKey"] == "STORE-12"
            assert client.get(exchange_url, headers=headers).json() == captured
            assert client.get(evidence_session, headers=headers).json()["snapshotId"] == SNAPSHOT_ID
            replay = client.put(f"{evidence_session}/evidence/{evidence_id}", json=REQUEST, headers=HEADERS)
            assert replay.json() == evidence_json
            assert client.get(f"{run_url}/handoff", headers=HEADERS).json() == run_json
    finally:
        with MongoClient[dict[str, object]](uri, timeoutMS=3000) as mongo:
            mongo.drop_database(database)


def test_exporter_receives_local_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import patch

    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "test")
    settings = Settings(
        api_key=SecretStr("test-only-key"),
        foundry_agent_mode="container_app",
        foundry_agent_version="2",
        process_agent_url=AnyHttpUrl("http://agent.test"),
    )
    app = create_app(settings, MemoryRepository(), run_repository=MemoryRuns())
    with (
        patch("ecommerce_store_ba.api.app.AsyncClient"),
        patch("ecommerce_store_ba.api.app.AzureMonitorTraceExporter") as exporter,
        TestClient(app),
    ):
        provider = exporter.call_args.kwargs["tracer_provider"]
        assert isinstance(provider, TracerProvider)
        assert provider.resource.attributes["service.name"] == "ecommerce-store-ba-api"


@pytest.mark.parametrize("key", ["ba_validation_kind", "ba_validation_count", "ba_validation_path"])
def test_drops_unsafe_validation_metadata(key: str) -> None:
    from ecommerce_store_ba.infrastructure.diagnostics import ValidationIssue

    metadata: dict[str, object] = {
        "ba_validation_kind": "missing",
        "ba_validation_count": "2",
        "ba_validation_path": "steps.0.kind",
    }
    metadata[key] = "private-value"
    assert ValidationIssue.from_metadata(metadata) is None


def test_catalog_get_keeps_response_contract_and_scenario_in_hosted_request() -> None:
    parameters = [{"name": "amount", "in": "query", "required": True, "schema": {"type": "integer"}}]
    responses = {
        "200": {
            "description": "Phones",
            "content": {
                "application/json": {
                    "schema": {"type": "array", "items": {"$ref": "#/components/schemas/MobilePhoneDto"}}
                }
            },
        },
        "400": {"description": "Invalid amount"},
        "500": {"description": "Failure"},
    }
    questions: list[str] = []

    def upstream(request: Request) -> Response:
        if request.method == "GET":
            return knowledge_response(request)
        question = loads(request.content)["question"]
        questions.append(question)
        source = _source("openapi", "https://docs.example.test/openapi.json")
        contract = {
            "type": "api_contract",
            "title": "List phones",
            "method": "GET",
            "path": "/mobile-phones",
            "operationId": "GetMobilePhones",
            "mediaType": "",
            "requestSchema": {},
            "exampleRequest": None,
            "exampleOrigin": "unavailable",
            "exampleSchemaValid": None,
            "referenceSchemas": {"MobilePhoneDto": {"type": "object"}},
            "sourceIds": ["openapi"],
            "description": "List active phones by name.",
            "parameters": parameters,
            "responses": responses,
        }
        sections: list[object] = [contract]
        sources = [source]
        if question == "GET /mobile-phones":
            sources.append(_source("bdd", ALLURE_URL))
            sections.append(
                {
                    "type": "scenario",
                    "title": "List phones",
                    "content": "Then two phones are returned",
                    "sourceIds": ["bdd"],
                    "executionStatus": "passed",
                }
            )
        return Response(
            200,
            json={
                "service": "products",
                "requestId": str(uuid4()),
                "isDemo": False,
                "snapshotId": SNAPSHOT_ID,
                "sections": sections,
                "sources": sources,
                "limitations": [],
            },
        )

    app = create_app(knowledge_settings(), MemoryRepository(), knowledge_transport=MockTransport(upstream))
    with TestClient(app) as client:
        session = client.post("/api/v1/sessions", json={"operation": "model-flow"}, headers=HEADERS)
        url = f"/api/v1/sessions/{session.json()['id']}/evidence/{uuid4()}"
        body = {"service": "products", "method": "GET", "path": "/mobile-phones"}
        result = client.put(url, json=body, headers=HEADERS)
        assert result.status_code == 200
        assert client.put(url, json=body, headers=HEADERS).json() == result.json()
        evidence = EvidenceBundle.model_validate(result.json()["response"])
    assert questions == ["GET /mobile-phones contract and validation", "GET /mobile-phones"]

    steps = [
        Step(id="start", actor_id="catalog", kind="start", label="Request phones", source_ids=["openapi"]),
        Step(id="list", actor_id="catalog", kind="task", label="List phones", source_ids=["openapi"]),
        Step(id="end", actor_id="catalog", kind="end", label="Return phones", source_ids=["openapi"]),
    ]
    expected = ProcessDraft(
        title="List mobile phones",
        actors=[Actor(id="catalog", name="Products")],
        steps=steps,
        transitions=[
            Transition(from_id=a, to_id=b, kind="main", condition="", source_ids=["openapi"])
            for a, b in (("start", "list"), ("list", "end"))
        ],
        acceptance_criteria=[
            AcceptanceCriterion(
                title="Limit results", given="Two phones", when="Request two", then="Return both", source_ids=["bdd"]
            )
        ],
        open_questions=[],
    )

    def hosted(request: Request) -> Response:
        payload = loads(loads(request.content)["input"])["knowledgeEvidence"]
        assert payload["contract"]["parameters"] == parameters
        assert payload["contract"]["responses"] == responses
        assert payload["contract"]["description"] == "List active phones by name."
        assert payload["scenarios"][0]["executionStatus"] == "passed"
        assert payload["missingEvidence"] == ["validation"]
        return Response(
            200,
            json={
                "id": "resp-catalog",
                "model": "test",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": expected.model_dump_json(by_alias=True)}],
                    }
                ],
            },
        )

    async def exercise() -> None:
        async with AsyncClient(base_url="https://foundry.test/", transport=MockTransport(hosted)) as client:
            agent = FoundryProcessAgent(client, lambda: "token", "ba", "3", 6000, mode="hosted")
            draft, _ = await agent.draft(evidence, None)
            assert draft == expected

    run(exercise())
