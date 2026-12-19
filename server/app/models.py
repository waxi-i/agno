"""Build the chat model from settings, so plugins and agents share one provider config."""

from typing import Any, Dict, Optional

from agno.models.base import Model

from app.config import settings


def create_model(model_id: Optional[str] = None) -> Model:
    provider = settings.model_provider.lower()
    kwargs: Dict[str, Any] = {"id": model_id or settings.model_id}
    if settings.model_base_url:
        kwargs["base_url"] = settings.model_base_url
    if settings.model_api_key:
        kwargs["api_key"] = settings.model_api_key

    if provider == "dashscope":
        from agno.models.dashscope import DashScope

        return DashScope(**kwargs)
    if provider == "deepseek":
        from agno.models.deepseek import DeepSeek

        return DeepSeek(**kwargs)
    if provider == "openai":
        from agno.models.openai import OpenAIResponses

        return OpenAIResponses(**kwargs)
    if provider == "anthropic":
        from agno.models.anthropic import Claude

        return Claude(**kwargs)
    if provider == "openai_like":
        from agno.models.openai.like import OpenAILike

        return OpenAILike(**kwargs)
    raise ValueError(
        f"Unknown MODEL_PROVIDER '{settings.model_provider}'. "
        "Use one of: dashscope, deepseek, openai, anthropic, openai_like."
    )
