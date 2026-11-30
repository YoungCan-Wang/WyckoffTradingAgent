"""Runtime LLM configuration for Step3 compliance reports."""

from __future__ import annotations

from core.compliance_report import DEFAULT_MAX_OUTPUT_TOKENS, EFFICIENCY_PROVIDER, ComplianceLLMConfig
from integrations.llm_client import provider_fallbacks, provider_route_chain, resolve_provider_name
from utils.env import env_bool as _env_bool
from utils.env import env_int as _env_int


def _to_compliance_config(
    route: dict[str, str],
    *,
    retries: int,
    max_output_tokens: int,
    fallback_configs: tuple[ComplianceLLMConfig, ...] = (),
) -> ComplianceLLMConfig:
    provider = route["provider"]
    return ComplianceLLMConfig(
        provider=provider,
        api_key=route["api_key"],
        model=route["model"],
        base_url=route.get("base_url") or "",
        source=provider,
        retries=retries,
        max_output_tokens=max_output_tokens,
        fallback_configs=fallback_configs,
    )


def compliance_llm_config_from_env() -> ComplianceLLMConfig | None:
    if not _env_bool("STEP3_COMPLIANCE_LLM_ENABLED", True):
        return None
    primary = resolve_provider_name("STEP3_COMPLIANCE_LLM_PROVIDER", EFFICIENCY_PROVIDER)
    default_fallbacks = "deepseek,efficiency" if primary == "gemini" else "deepseek,gemini"
    fallbacks = provider_fallbacks("STEP3_COMPLIANCE_LLM_FALLBACK_PROVIDERS", default_fallbacks)
    routes = provider_route_chain(primary, fallbacks)
    if not routes:
        return None
    retries = max(_env_int("STEP3_COMPLIANCE_MAX_RETRIES", 1), 0)
    max_output_tokens = max(_env_int("STEP3_COMPLIANCE_MAX_OUTPUT_TOKENS", DEFAULT_MAX_OUTPUT_TOKENS), 512)
    fallback_configs = tuple(
        _to_compliance_config(route, retries=retries, max_output_tokens=max_output_tokens) for route in routes[1:]
    )
    return _to_compliance_config(
        routes[0],
        retries=retries,
        max_output_tokens=max_output_tokens,
        fallback_configs=fallback_configs,
    )
