from asyncio import to_thread
from collections.abc import Callable
from logging import getLogger
from typing import Annotated
from uuid import UUID

from azure.core.exceptions import AzureError
from httpx2 import AsyncClient, RequestError
from opentelemetry.trace import Span, SpanKind, StatusCode, Tracer, get_tracer
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import BaseModel, Field, JsonValue, ValidationError

from ecommerce_store_ba.application.knowledge import EvidenceBundle
from ecommerce_store_ba.application.run_errors import AgentResponseError, AgentTimeoutError, AgentUnavailableError
from ecommerce_store_ba.application.run_models import AgentReceipt, JiraContext
from ecommerce_store_ba.application.session_service import canonical_json
from ecommerce_store_ba.domain.process import ProcessDraft
from ecommerce_store_ba.infrastructure.diagnostics import ValidationIssue
from ecommerce_store_ba.infrastructure.settings import ProcessAgentMode

FOUNDRY_SCOPE = "https://ai.azure.com/.default"
AGENT_ERROR_CODES = frozenset(
    {
        "invalid_input",
        "invalid_schema",
        "invalid_source_reference",
        "model_connection_error",
        "model_failed",
        "model_http_error",
        "model_refused",
        "model_timeout",
        "model_unavailable",
    }
)
logger = getLogger(__name__)


class _Content(BaseModel):
    type: str
    text: str | None = None


class _Item(BaseModel):
    type: str
    content: list[_Content] = Field(default_factory=list[_Content])


class _Response(BaseModel):
    id: Annotated[str, Field(min_length=1)]
    model: Annotated[str, Field(min_length=1)]
    status: str
    output: list[_Item]
    metadata: dict[str, JsonValue] | None = None


class FoundryProcessAgent:
    def __init__(
        self,
        client: AsyncClient,
        token: Callable[[], str] | None,
        name: str,
        version: str,
        max_output_tokens: int,
        *,
        mode: ProcessAgentMode = "prompt",
        tracer: Tracer | None = None,
    ) -> None:
        self._client = client
        self._token = token
        self._name = name
        self._version = version
        self._max_output_tokens = max_output_tokens
        self._mode = mode
        self._tracer = tracer or get_tracer(__name__)

    async def draft(
        self, evidence: EvidenceBundle, jira: JiraContext | None, *, run_id: UUID | None = None
    ) -> tuple[ProcessDraft, AgentReceipt]:
        payload = canonical_json(
            {
                "knowledgeEvidence": evidence.model_dump(mode="json", by_alias=True),
                "jiraRequirements": (
                    {"sourceId": jira.source_id, **jira.model_dump(mode="json", by_alias=True)}
                    if jira is not None
                    else None
                ),
            }
        )
        if self._mode != "prompt":
            return await self._draft_responses(payload, run_id)
        # Foundry rejects text.format overrides when a saved agent is specified.
        schema = canonical_json(ProcessDraft.model_json_schema(by_alias=True))
        return await self._request(
            "openai/v1/responses",
            {
                "agent_reference": {"type": "agent_reference", "name": self._name, "version": self._version},
                "input": [
                    {
                        "type": "message",
                        "role": "developer",
                        "content": (
                            "Return exactly one JSON object matching this schema, without Markdown "
                            f"or surrounding text.\n{schema}"
                        ),
                    },
                    {"type": "message", "role": "user", "content": payload},
                ],
                "tool_choice": "none",
                "store": False,
                "max_output_tokens": self._max_output_tokens,
            },
        )

    async def _draft_responses(self, payload: str, run_id: UUID | None) -> tuple[ProcessDraft, AgentReceipt]:
        hosted = self._mode == "hosted"
        with self._tracer.start_as_current_span(
            "ba.hosted_agent" if hosted else "ba.container_app_agent",
            kind=SpanKind.CLIENT,
            attributes={"gen_ai.agent.name": self._name, "ba.agent_version": self._version},
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            headers = {"x-agent-version-override": self._version} if hosted else {}
            if run_id is not None:
                headers["x-client-run-id"] = str(run_id)
                span.set_attribute("ba.run_id", str(run_id))
            TraceContextTextMapPropagator().inject(headers)
            try:
                draft, receipt = await self._request(
                    f"agents/{self._name}/endpoint/protocols/openai/responses" if hosted else "responses",
                    {"input": payload, "store": False, "stream": False},
                    params={"api-version": "v1"} if hosted else None,
                    headers=headers,
                    span=span,
                )
            except (AgentResponseError, AgentTimeoutError, AgentUnavailableError) as error:
                span.set_attribute("error.type", type(error).__name__)
                span.set_status(StatusCode.ERROR)
                raise
            span.set_attribute("gen_ai.response.id", receipt.response_id)
            span.set_attribute("gen_ai.response.model", receipt.model)
            span.set_status(StatusCode.OK)
            return draft, receipt

    async def _request(
        self,
        path: str,
        body: dict[str, JsonValue],
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        span: Span | None = None,
    ) -> tuple[ProcessDraft, AgentReceipt]:
        try:
            request_headers = dict(headers or {})
            if self._token is not None:
                request_headers["Authorization"] = f"Bearer {await to_thread(self._token)}"
            response = await self._client.post(
                path,
                params=params,
                headers=request_headers,
                json=body,
            )
        except (AzureError, RequestError) as exc:
            logger.warning("BA process agent request failed (%s): %s", self._mode, type(exc).__name__)
            raise AgentUnavailableError from None
        if span is not None:
            span.set_attribute("http.response.status_code", response.status_code)
            if request_id := response.headers.get("x-ms-request-id") or response.headers.get("x-request-id"):
                span.set_attribute("ba.provider_request_id", request_id)
        if not response.is_success:
            logger.warning("BA process agent request failed (%s): HTTP %s", self._mode, response.status_code)
            raise AgentUnavailableError
        try:
            result = _Response.model_validate_json(response.content)
            if result.status != "completed":
                code = (result.metadata or {}).get("ba_error_code")
                if isinstance(code, str) and code in AGENT_ERROR_CODES and span is not None:
                    span.set_attribute("ba.error_code", code)
                    if code == "invalid_schema" and result.metadata:
                        issue = ValidationIssue.from_metadata(dict(result.metadata))
                        if issue:
                            issue.record(span)
                if code == "model_timeout":
                    raise AgentTimeoutError
                raise AgentResponseError
            content = [block for item in result.output if item.type == "message" for block in item.content]
            text = [block.text for block in content if block.type == "output_text" and block.text]
            if len(text) != 1 or any(block.type == "refusal" for block in content):
                raise AgentResponseError
            draft = ProcessDraft.model_validate_json(text[0])
        except ValidationError as exc:
            if span is not None:
                span.set_attribute("ba.error_code", "invalid_schema")
                ValidationIssue.from_error(exc).record(span)
            raise AgentResponseError from None
        return draft, AgentReceipt(name=self._name, version=self._version, response_id=result.id, model=result.model)
