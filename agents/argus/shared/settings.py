from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LLMProvider = Literal["auto", "gemini", "openai", "heuristic", "fake"]
EmbeddingsProvider = Literal["fastembed", "fake"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    nats_url: str = "nats://localhost:4222"
    database_url: str = "postgresql+asyncpg://argus:argus@localhost:5432/argus"
    prometheus_url: str = "http://localhost:9090"
    loki_url: str = "http://localhost:3100"
    docker_host: str = "unix:///var/run/docker.sock"
    topology_path: Path = Path("infra/topology.yaml")
    gateway_url: str = "http://localhost:8080"
    admin_token: SecretStr = SecretStr("change-me-admin-token")

    llm_provider: LLMProvider = "auto"
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-2.5-flash"
    openai_api_key: SecretStr | None = None
    openai_model: str = "gpt-4o-mini"
    llm_timeout_sec: float = Field(default=20.0, gt=0)

    embeddings_provider: EmbeddingsProvider = "fastembed"
    chroma_path: Path = Path("data/chroma")
    argus_memory_enabled: bool = True
    memory_fast_path_similarity: float = Field(default=0.90, ge=0, le=1)

    safety_max_actions_per_hour: int = Field(default=3, ge=0)
    safety_cooldown_sec: int = Field(default=900, ge=0)

    observer_interval_sec: float = Field(default=5.0, gt=0)
    observer_window_sec: int = Field(default=300, gt=0)
    observer_min_samples: int = Field(default=24, gt=1)
    observer_zscore_threshold: float = Field(default=3.0, gt=0)
    observer_consecutive_breaches: int = Field(default=2, ge=1)

    correlation_window_sec: int = Field(default=30, gt=0)
    orchestrator_tick_sec: float = Field(default=1.0, gt=0)
    proposed_human_timeout_sec: int = Field(default=600, gt=0)

    verify_probes: int = Field(default=3, ge=1)
    verify_probe_interval_sec: float = Field(default=5.0, gt=0)

    log_level: str = "info"
    dashboard_host: str = "0.0.0.0"
    dashboard_port: int = Field(default=8000, ge=1, le=65535)
    metrics_port: int = Field(default=0, ge=0, le=65535)
    postmortem_dir: Path = Path("docs/postmortems")
    runbook_dir: Path | None = None

    @field_validator("log_level")
    @classmethod
    def _lower(cls, value: str) -> str:
        level = value.lower()
        if level not in {"debug", "info", "warning", "error"}:
            msg = f"invalid LOG_LEVEL {value!r}"
            raise ValueError(msg)
        return level

    @property
    def resolved_llm_provider(self) -> Literal["gemini", "openai", "heuristic", "fake"]:
        if self.llm_provider != "auto":
            return self.llm_provider
        if self.gemini_api_key and self.gemini_api_key.get_secret_value():
            return "gemini"
        if self.openai_api_key and self.openai_api_key.get_secret_value():
            return "openai"
        return "heuristic"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
