"""Configurable daily LLM request and token budget tracker."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from sentinel.state.repository import StateRepository


class BudgetStatus(BaseModel):
    """Snapshot of current daily LLM budget consumption."""

    model_config = ConfigDict(frozen=True)

    usage_date: str
    requests_used: int
    tokens_used: int
    daily_request_limit: int
    daily_token_limit: int
    exhausted: bool


class LLMBudgetTracker:
    """Enforces configurable daily request and token budgets (persisted if repo provided)."""

    def __init__(
        self,
        *,
        daily_request_limit: int = 200,
        daily_token_limit: int = 100_000,
        state_repo: StateRepository | None = None,
    ) -> None:
        self.daily_request_limit = daily_request_limit
        self.daily_token_limit = daily_token_limit
        self._state_repo = state_repo
        self._lock = threading.Lock()
        self._memory_usage: dict[str, dict[str, int]] = {}

    @staticmethod
    def _today_utc() -> str:
        return datetime.now(UTC).strftime("%Y-%m-%d")

    def get_status(self) -> BudgetStatus:
        """Inspect current UTC-day LLM budget consumption."""
        today = self._today_utc()
        if self._state_repo is not None:
            usage = self._state_repo.get_daily_llm_usage(today)
        else:
            with self._lock:
                usage = dict(
                    self._memory_usage.get(
                        today,
                        {
                            "request_count": 0,
                            "prompt_tokens": 0,
                            "completion_tokens": 0,
                            "total_tokens": 0,
                        },
                    )
                )
        req_used = usage["request_count"]
        tok_used = usage["total_tokens"]
        exhausted = (
            req_used >= self.daily_request_limit
            or tok_used >= self.daily_token_limit
        )
        return BudgetStatus(
            usage_date=today,
            requests_used=req_used,
            tokens_used=tok_used,
            daily_request_limit=self.daily_request_limit,
            daily_token_limit=self.daily_token_limit,
            exhausted=exhausted,
        )

    def can_consume(self, *, estimated_tokens: int = 0) -> bool:
        """Return True iff another request fits within request and token limits."""
        status = self.get_status()
        if status.requests_used + 1 > self.daily_request_limit:
            return False
        if status.tokens_used >= self.daily_token_limit:
            return False
        return not (
            estimated_tokens > 0
            and status.tokens_used + estimated_tokens > self.daily_token_limit
        )

    def record_usage(
        self,
        *,
        requests: int = 1,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
    ) -> BudgetStatus:
        """Record actual request and token consumption."""
        today = self._today_utc()
        effective_total = total_tokens or (prompt_tokens + completion_tokens)
        if self._state_repo is not None:
            self._state_repo.record_daily_llm_usage(
                today,
                requests=requests,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=effective_total,
            )
        else:
            with self._lock:
                cur = self._memory_usage.setdefault(
                    today,
                    {
                        "request_count": 0,
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "total_tokens": 0,
                    },
                )
                cur["request_count"] += requests
                cur["prompt_tokens"] += prompt_tokens
                cur["completion_tokens"] += completion_tokens
                cur["total_tokens"] += effective_total
        return self.get_status()
