"""ChatOpenAI factory for the Digital.ai LLM service, with token refresh and preflight."""
from __future__ import annotations

import httpx
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI

from mstr2pbi.config import Settings
from mstr2pbi.llm.auth import AuthTokenError, OpenIDConfigError, TokenProvider


class PreflightError(RuntimeError):
    """The LLM is not usable (auth failed, request failed, or no tool call)."""


def get_llm(settings: Settings, *, http_client: httpx.Client | None = None,
            token_provider: TokenProvider | None = None) -> ChatOpenAI:
    s = settings.llm
    # both are sent as X-Digitalai-* headers on every request; empty ones are rejected
    # by the service with an unhelpful error, so fail here with a clear message
    missing = [f"llm.{k}" for k in ("account_id", "app_name")
               if not (getattr(s, k) or "").strip()]
    if missing:
        raise PreflightError(f"{' and '.join(missing)} must be set in the config "
                             "(sent as the X-Digitalai-Account-ID / X-Digitalai-AppName headers)")
    provider = token_provider or TokenProvider(s)
    extra = {"http_client": http_client} if http_client is not None else {}
    # Callable api_key is invoked by the OpenAI SDK per request, so the token
    # is refreshed during long runs. SDK retries 429/5xx with exponential backoff.
    return ChatOpenAI(
        base_url=s.llm_service_url,
        model=s.model_name,
        temperature=s.temperature,
        max_completion_tokens=s.max_completion_tokens,
        timeout=s.timeout_seconds,
        max_retries=s.max_retries,
        default_headers={
            "X-Digitalai-Account-ID": s.account_id or "",
            "X-Digitalai-AppName": s.app_name or "",
        },
        api_key=provider.token,
        **extra,
    )


@tool
def ping(value: str) -> str:
    """Echo the value back. Always call this tool."""
    return value


def preflight(llm: ChatOpenAI) -> None:
    """Verify auth and tool calling with one request; raise PreflightError otherwise."""
    try:
        msg = llm.bind_tools([ping]).invoke(
            "Call the ping tool with value 'pong'. Do not answer in text.")
    except (AuthTokenError, OpenIDConfigError) as exc:
        raise PreflightError(f"LLM authentication failed: {exc}") from None
    except Exception as exc:  # noqa: BLE001 - surface class only, never request details
        status = getattr(exc, "status_code", None)
        detail = f" (HTTP {status})" if isinstance(status, int) else ""
        raise PreflightError(f"LLM request failed: {type(exc).__name__}{detail}") from None
    if not getattr(msg, "tool_calls", None):
        raise PreflightError(
            "LLM responded but did not call the test tool; the model/service may not support tool calling")
