"""Runtime settings, read from environment variables (see server/.env.example)."""

from dataclasses import dataclass, field
from os import getenv
from typing import List, Optional


def _split(value: Optional[str]) -> List[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    sqlite_file: str = field(default_factory=lambda: getenv("SQLITE_FILE", "/app/data/agno.db"))
    # Any OpenAI-compatible API: base URL, key and model name are all required
    model_id: Optional[str] = field(default_factory=lambda: getenv("MODEL_ID") or None)
    # Models the chat page can pick from (same base URL and key); MODEL_ID is the default
    model_ids: List[str] = field(default_factory=lambda: _split(getenv("MODEL_IDS")))
    # Context window, in tokens, the chat page measures context use against
    model_context_window: int = field(default_factory=lambda: int(getenv("MODEL_CONTEXT_WINDOW") or 128000))
    # Fold older turns into a summary once a request reaches this many tokens; 0 turns it off.
    # Unset: 60% of the context window.
    compact_at_tokens: Optional[int] = field(
        default_factory=lambda: int(getenv("COMPACT_AT_TOKENS")) if getenv("COMPACT_AT_TOKENS") else None
    )
    # Time zone the schedules page suggests for new schedules
    schedule_timezone: str = field(default_factory=lambda: getenv("SCHEDULE_TIMEZONE", "Asia/Shanghai"))
    model_base_url: Optional[str] = field(default_factory=lambda: getenv("MODEL_BASE_URL") or None)
    model_api_key: Optional[str] = field(default_factory=lambda: getenv("MODEL_API_KEY") or None)
    plugins_dir: str = field(default_factory=lambda: getenv("PLUGINS_DIR", "/app/plugins"))
    # Comma-separated plugin names to load; empty loads every plugin in plugins_dir
    enabled_plugins: List[str] = field(default_factory=lambda: _split(getenv("PLUGINS")))
    # When true, a plugin that fails to load stops the server instead of being skipped
    plugins_strict: bool = field(default_factory=lambda: getenv("PLUGINS_STRICT", "false").lower() == "true")

    def compaction_threshold(self) -> int:
        if self.compact_at_tokens is not None:
            return self.compact_at_tokens
        return int(self.model_context_window * 0.6)

    def available_models(self) -> List[str]:
        """MODEL_ID first, then the other MODEL_IDS, without duplicates."""
        models = [self.model_id] if self.model_id else []
        return models + [model for model in self.model_ids if model not in models]


settings = Settings()
