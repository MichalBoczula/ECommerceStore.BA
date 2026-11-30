from re import fullmatch
from typing import Literal, Self

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ProcessAgentMode = Literal["prompt", "hosted", "container_app"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="BA_")
    api_key: SecretStr = SecretStr("")
    mongodb_uri: SecretStr = SecretStr("mongodb://localhost:27017")
    mongodb_database: str = "ecommerce_store_ba"
    knowledge_api_url: AnyHttpUrl | None = None
    knowledge_api_key: SecretStr = SecretStr("")
    foundry_project_endpoint: AnyHttpUrl | None = None
    foundry_agent_mode: ProcessAgentMode = "prompt"
    foundry_agent_name: str = Field(default="ecommerce-business-analyst", min_length=1, max_length=63)
    foundry_agent_version: str | None = Field(default=None, min_length=1, max_length=64)
    foundry_max_output_tokens: int = Field(default=6000, ge=256, le=16000)
    process_agent_url: AnyHttpUrl | None = None
    jira_site_url: AnyHttpUrl | None = None
    jira_api_url: AnyHttpUrl | None = None
    jira_email: str = ""
    jira_api_token: SecretStr = SecretStr("")
    jira_project_key: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]*$")
    jira_issue_type_id: str | None = Field(default=None, pattern=r"^[0-9]+$")

    @field_validator("foundry_project_endpoint", "jira_site_url", "jira_api_url")
    @classmethod
    def validate_provider_url(cls, url: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if url is not None and (
            url.scheme != "https" or url.username is not None or url.query is not None or url.fragment is not None
        ):
            raise ValueError("Provider URL must use HTTPS and contain no credentials, query or fragment.")
        return url

    @field_validator("foundry_project_endpoint")
    @classmethod
    def validate_foundry_project(cls, url: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if url is not None and (
            not (url.host or "").endswith(".services.ai.azure.com")
            or not fullmatch(r"/api/projects/[A-Za-z0-9_-]+/?", url.path or "")
        ):
            raise ValueError("Supply the Azure Foundry project endpoint.")
        return url

    @field_validator("process_agent_url")
    @classmethod
    def validate_process_agent_url(cls, url: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if url is not None and (
            url.username is not None
            or url.password is not None
            or url.query is not None
            or url.fragment is not None
            or url.path not in ("", "/", None)
        ):
            raise ValueError("Supply the internal process agent origin without a path, credentials, query or fragment.")
        return url

    @model_validator(mode="after")
    def validate_process_agent(self) -> Self:
        if self.foundry_agent_mode != "prompt" and (
            not fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", self.foundry_agent_name)
            or not fullmatch(r"[A-Za-z0-9_.-]{1,64}", self.foundry_agent_version or "")
        ):
            raise ValueError("Responses agents need an agent name and a version.")
        if self.foundry_agent_mode == "hosted" and self.foundry_project_endpoint is None:
            raise ValueError("Hosted mode needs a Foundry project endpoint.")
        if self.foundry_agent_mode == "container_app" and self.process_agent_url is None:
            raise ValueError("Container Apps mode needs the internal process agent origin.")
        return self
