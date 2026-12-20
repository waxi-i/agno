"""Build the chat model: any OpenAI-compatible chat completions API."""

from typing import Optional

from agno.models.openai.like import OpenAILike

from app.config import settings


def create_model(model_id: Optional[str] = None) -> OpenAILike:
    missing = [
        name
        for name, value in (
            ("MODEL_BASE_URL", settings.model_base_url),
            ("MODEL_API_KEY", settings.model_api_key),
            ("MODEL_ID", model_id or settings.model_id),
        )
        if not value
    ]
    if missing:
        raise ValueError(f"Set {', '.join(missing)} in .env")
    return OpenAILike(
        id=model_id or settings.model_id,
        base_url=settings.model_base_url,
        api_key=settings.model_api_key,
    )
