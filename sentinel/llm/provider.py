"""Provider-independent LLM interface and OpenAI-compatible HTTP adapter."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from sentinel.config import LLMSettings
from sentinel.llm.models import LLMGuardrailError, LLMProviderError
from sentinel.privacy.models import SanitizedBundle

_SERVICE_CAPABILITY = object()


@dataclass(frozen=True)
class LLMCompletionResult:
    """Completion text paired with observed retry and token-usage telemetry."""

    content: str
    retries: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass(frozen=True)
class SanitizedLLMRequest:
    """Capability-gated, privacy-verified prompt bundle accepted by LLM providers."""

    system_prompt: str
    user_prompt: str
    sanitized_bundle: SanitizedBundle
    max_tokens: int
    _capability: object = None

    def assert_authorized(self) -> None:
        """Fail closed unless issued by InvoiceReasoningService with verified bundle."""
        if self._capability is not _SERVICE_CAPABILITY:
            raise LLMGuardrailError(
                "Direct provider calls outside InvoiceReasoningService are forbidden."
            )
        if not self.sanitized_bundle.report.verified:
            raise LLMGuardrailError(
                "External LLM request rejected: PrivacyShield verification flag is False."
            )


def build_authorized_request(
    *,
    system_prompt: str,
    user_prompt: str,
    sanitized_bundle: SanitizedBundle,
    max_tokens: int,
) -> SanitizedLLMRequest:
    """Internal helper used exclusively by InvoiceReasoningService."""
    if not sanitized_bundle.report.verified:
        raise LLMGuardrailError("Cannot build LLM request from unverified payload.")
    return SanitizedLLMRequest(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        sanitized_bundle=sanitized_bundle,
        max_tokens=max_tokens,
        _capability=_SERVICE_CAPABILITY,
    )


class LLMProvider(Protocol):
    """Provider-independent interface for structured completion generation."""

    model_name: str

    def generate_structured(self, request: SanitizedLLMRequest) -> str:
        """Send a privacy-verified prompt to the LLM and return raw text/JSON."""
        ...


class OpenAICompatibleProvider:
    """Configurable OpenAI-compatible / Ollama chat-completions adapter via httpx."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout_seconds: float = 10.0,
        max_retries: int = 1,
        max_tokens: int = 350,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model_name = model
        self._api_key = api_key
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.max_tokens = max_tokens
        self._transport = transport

    @classmethod
    def from_settings(cls, settings: LLMSettings) -> OpenAICompatibleProvider:
        """Construct an OpenAICompatibleProvider from LLMSettings."""
        return cls(
            base_url=settings.llm_base_url,
            model=settings.llm_model,
            api_key=settings.llm_api_key,
            timeout_seconds=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
            max_tokens=settings.llm_max_tokens,
        )

    def generate_structured(self, request: SanitizedLLMRequest) -> str:
        """Execute a bounded, privacy-verified chat-completion request."""
        return self.generate_structured_with_usage(request).content

    def generate_structured_with_usage(
        self,
        request: SanitizedLLMRequest,
    ) -> LLMCompletionResult:
        """Execute a bounded, privacy-verified completion and return usage telemetry."""
        if not isinstance(request, SanitizedLLMRequest):
            raise LLMGuardrailError(
                "Provider requires a SanitizedLLMRequest verified by PrivacyShield."
            )
        request.assert_authorized()

        effective_max_tokens = min(request.max_tokens, self.max_tokens)
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        payload: dict[str, Any] = {
            "model": self.model_name,
            "temperature": 0.0,
            "max_tokens": effective_max_tokens,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": request.system_prompt},
                {"role": "user", "content": request.user_prompt},
            ],
        }
        endpoint = f"{self.base_url}/chat/completions"

        last_exc: Exception | None = None
        attempts = self.max_retries + 1
        retries_used = 0
        with httpx.Client(timeout=self.timeout_seconds, transport=self._transport) as client:
            for attempt_idx in range(attempts):
                if attempt_idx > 0:
                    retries_used += 1
                try:
                    response = client.post(endpoint, json=payload, headers=headers)
                    if response.status_code in (429, 500, 502, 503, 504):
                        last_exc = LLMProviderError(
                            f"Transient LLM HTTP status {response.status_code}"
                        )
                        continue
                    if response.status_code >= 400:
                        raise LLMProviderError(
                            f"LLM provider returned HTTP status {response.status_code}"
                        )
                    body = response.json()
                    content = body["choices"][0]["message"]["content"]
                    if not isinstance(content, str) or not content.strip():
                        raise LLMProviderError("LLM provider returned empty content")
                    usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
                    prompt_toks = int(usage.get("prompt_tokens") or 0)
                    comp_toks = int(usage.get("completion_tokens") or 0)
                    total_toks = int(usage.get("total_tokens") or (prompt_toks + comp_toks))
                    return LLMCompletionResult(
                        content=content,
                        retries=retries_used,
                        prompt_tokens=prompt_toks,
                        completion_tokens=comp_toks,
                        total_tokens=total_toks,
                    )
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_exc = LLMProviderError(
                        f"LLM transport/timeout error: {type(exc).__name__}"
                    )
                except (KeyError, IndexError, TypeError, ValueError) as exc:
                    raise LLMProviderError(
                        "Malformed response envelope from LLM provider"
                    ) from exc

        raise last_exc or LLMProviderError("LLM provider failed after bounded retries")
