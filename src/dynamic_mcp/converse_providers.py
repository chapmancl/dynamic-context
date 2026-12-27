"""Model providers: each supplies a client whose converse() returns a Bedrock Converse-shaped reply."""

import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict, Tuple

logger = logging.getLogger(__name__)


@dataclass
class Provider:
    factory: Callable[[Any], Any]
    cache_points: bool = False
    retry_callback: bool = False


def _bedrock(settings):
    try:
        import boto3
        from botocore.config import Config as BotoConfig
    except ImportError as error:
        from .extras import missing_extra_error

        raise missing_extra_error("LLM_PROVIDER=bedrock", "aws") from error

    return boto3.client(
        "bedrock-runtime",
        region_name=settings.aws_region,
        config=BotoConfig(
            read_timeout=120,
            connect_timeout=10,
            retries={"max_attempts": 2, "mode": "adaptive"},
        ),
    )


def _grove(settings):
    from .grove_converse import GroveConverseClient

    return GroveConverseClient.from_settings(settings)


def _openai(settings):
    from .openai_converse import OpenAIConverseClient

    return OpenAIConverseClient.from_settings(settings)


def _azure_openai(settings):
    from .openai_converse import OpenAIConverseClient

    return OpenAIConverseClient.from_settings(settings, azure=True)


def _gemini(settings):
    from .gemini_converse import GeminiConverseClient

    return GeminiConverseClient.from_settings(settings)


def _anthropic(settings):
    from .anthropic_converse import AnthropicConverseClient

    return AnthropicConverseClient.from_settings(settings)


def _none(settings):
    # LLM_PROVIDER=none: no chat model. Embeddings, rerank and memory storage/recall still work;
    # operations that need a model (memory reflect's summary) report that none is configured.
    return None


PROVIDERS: Dict[str, Provider] = {
    "none": Provider(_none),
    "bedrock": Provider(_bedrock, cache_points=True),
    "grove": Provider(_grove, retry_callback=True),
    "openai": Provider(_openai),
    "azure_openai": Provider(_azure_openai),
    "gemini": Provider(_gemini),
    "anthropic": Provider(_anthropic, cache_points=True),
}


def register_provider(name: str, provider: Provider) -> None:
    PROVIDERS[name.lower()] = provider


def create_converse_client(settings) -> Tuple[Any, Provider]:
    name = getattr(settings, "LLM_PROVIDER", "bedrock").lower()
    provider = PROVIDERS.get(name)
    if provider is None:
        raise ValueError(
            f"Unknown LLM_PROVIDER {name!r}; registered providers: {', '.join(sorted(PROVIDERS))}"
        )
    logger.info("LLM provider: %s (model=%s)", name, getattr(settings, "LLM_MODEL_ID", None))
    return provider.factory(settings), provider
