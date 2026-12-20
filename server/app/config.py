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
    model_base_url: Optional[str] = field(default_factory=lambda: getenv("MODEL_BASE_URL") or None)
    model_api_key: Optional[str] = field(default_factory=lambda: getenv("MODEL_API_KEY") or None)
    plugins_dir: str = field(default_factory=lambda: getenv("PLUGINS_DIR", "/app/plugins"))
    # Comma-separated plugin names to load; empty loads every plugin in plugins_dir
    enabled_plugins: List[str] = field(default_factory=lambda: _split(getenv("PLUGINS")))
    # When true, a plugin that fails to load stops the server instead of being skipped
    plugins_strict: bool = field(default_factory=lambda: getenv("PLUGINS_STRICT", "false").lower() == "true")

    def available_models(self) -> List[str]:
        """MODEL_ID first, then the other MODEL_IDS, without duplicates."""
        models = [self.model_id] if self.model_id else []
        return models + [model for model in self.model_ids if model not in models]


settings = Settings()
