"""Reversible in-memory Privacy Shield with fail-closed post-sanitization verification."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from typing import Any

from pydantic import BaseModel

from sentinel.models.odoo import OdooPurchaseOrder, OdooVendor, OdooVendorBill
from sentinel.privacy.detector import (
    KnownSensitiveValue,
    collect_vendor_sensitive_values,
    detect_sensitive_spans,
)
from sentinel.privacy.models import (
    PrivacyDetectionError,
    PrivacyShieldError,
    PrivacyVerificationError,
    SanitizationReport,
    SanitizedBundle,
    SensitiveCategory,
)
from sentinel.reconciliation.models import BillReconciliationResult

DEFAULT_PRESERVE_KEYS: frozenset[str] = frozenset(
    {
        "id",
        "bill_id",
        "partner_id",
        "po_id",
        "order_id",
        "move_id",
        "po_line_id",
        "bill_line_id",
        "purchase_line_id",
        "product_id",
        "currency_id",
        "currency_name",
        "move_type",
        "state",
        "status",
        "discrepancy_type",
        "match_method",
        "invoice_date",
        "invoice_date_due",
        "write_date",
        "date_order",
        "amount_untaxed",
        "amount_tax",
        "amount_total",
        "amount_residual",
        "bill_amount_total",
        "expected_po_total",
        "quantity",
        "product_qty",
        "qty_received",
        "qty_invoiced",
        "bill_quantity",
        "po_quantity",
        "price_unit",
        "bill_unit_price",
        "po_unit_price",
        "discount",
        "price_subtotal",
        "price_total",
        "bill_subtotal",
        "po_subtotal",
        "difference",
        "supplier_rank",
        "active",
        "matched_po_ids",
        "matched_po_line_ids",
        "duplicate_of_bill_ids",
    }
)

_TOKEN_RE = re.compile(
    r"<(?:VENDOR_NAME|EMAIL|PHONE|TAX_ID|IBAN|BANK_ACCOUNT|CUSTOM_SECRET)_\d+>"
)


_COMPACT_CATEGORIES = frozenset(
    {SensitiveCategory.IBAN, SensitiveCategory.TAX_ID, SensitiveCategory.BANK_ACCOUNT}
)


def _canonical_key(category: SensitiveCategory, raw_value: str) -> tuple[SensitiveCategory, str]:
    if category in _COMPACT_CATEGORIES:
        return (category, re.sub(r"\s+", "", raw_value).casefold())
    return (category, raw_value.strip().casefold())


class PrivacySession:
    """In-memory-only tokenization and verification scope for one workflow execution."""

    def __init__(
        self,
        *,
        known_values: Sequence[KnownSensitiveValue] = (),
        preserve_keys: frozenset[str] = DEFAULT_PRESERVE_KEYS,
    ) -> None:
        self._known_values = list(known_values)
        self._preserve_keys = preserve_keys
        self._token_to_raw: dict[str, str] = {}
        self._raw_to_token: dict[tuple[SensitiveCategory, str], str] = {}
        self._counters: Counter[SensitiveCategory] = Counter()
        self._issued_by_category: Counter[str] = Counter()
        self._closed = False

    def __repr__(self) -> str:
        return (
            f"PrivacySession(closed={self._closed}, "
            f"tokens={len(self._token_to_raw)})"
        )

    __str__ = __repr__

    def __enter__(self) -> PrivacySession:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Discard all in-memory token mappings when execution scope ends."""
        self._token_to_raw.clear()
        self._raw_to_token.clear()
        self._known_values.clear()
        self._counters.clear()
        self._issued_by_category.clear()
        self._closed = True

    @property
    def is_closed(self) -> bool:
        """Whether the session has been closed and its mappings discarded."""
        return self._closed

    @property
    def token_count(self) -> int:
        """Number of active tokens in memory."""
        return len(self._token_to_raw)

    def _ensure_open(self) -> None:
        if self._closed:
            raise PrivacyShieldError(
                "PrivacySession is closed; in-memory token mappings have been discarded."
            )

    def register_known_values(
        self,
        vendors: Sequence[OdooVendor] = (),
        *,
        extra_values: Iterable[tuple[SensitiveCategory, str]] = (),
        additional_vendor_names: Iterable[str] = (),
    ) -> None:
        """Register additional known Odoo vendor PII values for the active session."""
        self._ensure_open()
        new_items = collect_vendor_sensitive_values(
            vendors,
            extra_values=extra_values,
            additional_vendor_names=additional_vendor_names,
        )
        existing_keys = {(item.category, item.value.casefold()) for item in self._known_values}
        for item in new_items:
            key = (item.category, item.value.casefold())
            if key not in existing_keys:
                existing_keys.add(key)
                self._known_values.append(item)

    def _get_or_create_token(
        self,
        category: SensitiveCategory,
        raw_value: str,
        *,
        existing_text: str,
    ) -> str:
        key = _canonical_key(category, raw_value)
        if key in self._raw_to_token:
            return self._raw_to_token[key]

        canonical_raw = self._resolve_canonical_original(category, raw_value)
        while True:
            self._counters[category] += 1
            candidate = f"<{category.value}_{self._counters[category]}>"
            if candidate not in self._token_to_raw and candidate not in existing_text:
                break

        self._raw_to_token[key] = candidate
        self._token_to_raw[candidate] = canonical_raw
        self._issued_by_category[category.value] += 1
        return candidate

    def _resolve_canonical_original(
        self,
        category: SensitiveCategory,
        matched_text: str,
    ) -> str:
        norm = _canonical_key(category, matched_text)
        for known in self._known_values:
            if known.category == category and _canonical_key(category, known.value) == norm:
                return known.value
        return matched_text

    def sanitize_text(self, text: str) -> str:
        """Detect and replace sensitive spans in text with deterministic in-memory tokens."""
        self._ensure_open()
        if not isinstance(text, str):
            raise PrivacyDetectionError(f"Expected str, got {type(text).__name__}")
        if not text:
            return text

        spans = detect_sensitive_spans(text, self._known_values)
        if not spans:
            return text

        parts: list[str] = []
        cursor = 0
        for span in spans:
            parts.append(text[cursor : span.start])
            token = self._get_or_create_token(
                span.category,
                span.raw_value,
                existing_text=text,
            )
            parts.append(token)
            cursor = span.end
        parts.append(text[cursor:])
        return "".join(parts)

    def sanitize_payload(self, payload: Any) -> Any:
        """Recursively sanitize a JSON-like payload while preserving financial/ID fields."""
        self._ensure_open()
        sanitized = self._sanitize_value(payload, key_name=None)
        self.verify_sanitized(sanitized)
        return sanitized

    def _sanitize_value(self, value: Any, *, key_name: str | None) -> Any:
        if isinstance(value, BaseModel):
            value = value.model_dump(mode="json")

        if isinstance(value, dict):
            return {
                str(k): self._sanitize_value(v, key_name=str(k))
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [self._sanitize_value(item, key_name=key_name) for item in value]
        if isinstance(value, tuple):
            return [self._sanitize_value(item, key_name=key_name) for item in value]
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, str):
            if key_name in self._preserve_keys:
                return value
            return self.sanitize_text(value)
        raise PrivacyDetectionError(
            f"Unsupported non-serializable type in payload: {type(value).__name__}"
        )

    def sanitize_invoice_context(
        self,
        bill: OdooVendorBill,
        *,
        vendor: OdooVendor | None = None,
        purchase_orders: Sequence[OdooPurchaseOrder] = (),
        reconciliation: BillReconciliationResult | None = None,
    ) -> SanitizedBundle:
        """Build, sanitize, and verify an analysis payload for one invoice context."""
        self._ensure_open()
        vendors = [vendor] if vendor is not None else []
        extra_names = [
            name
            for name in [bill.partner_name, *(po.partner_name for po in purchase_orders)]
            if name
        ]
        self.register_known_values(vendors, additional_vendor_names=extra_names)

        raw_context: dict[str, Any] = {
            "bill": bill.model_dump(mode="json"),
            "purchase_orders": [po.model_dump(mode="json") for po in purchase_orders],
        }
        if vendor is not None:
            raw_context["vendor"] = vendor.model_dump(mode="json")
        if reconciliation is not None:
            raw_context["reconciliation"] = reconciliation.model_dump(mode="json")

        sanitized = self.sanitize_payload(raw_context)
        report = self.verify_sanitized(sanitized)
        return SanitizedBundle(payload=sanitized, report=report)

    def verify_sanitized(self, sanitized_payload: Any) -> SanitizationReport:
        """Fail closed if any known raw sensitive value or unmasked PII pattern remains."""
        self._ensure_open()
        try:
            json.dumps(sanitized_payload)
        except (TypeError, ValueError) as exc:
            raise PrivacyVerificationError(
                "Sanitized payload is not JSON-serializable."
            ) from exc

        string_leaves: list[tuple[str, str]] = []
        self._collect_string_leaves(sanitized_payload, path="$", out=string_leaves)

        known_literals = list(self._known_values)
        for token_raw in self._token_to_raw.values():
            if len(token_raw.strip()) >= 3:
                known_literals.append(
                    KnownSensitiveValue(
                        category=SensitiveCategory.CUSTOM_SECRET,
                        value=token_raw,
                        source="tokenized_raw",
                    )
                )

        for path, text in string_leaves:
            if not text:
                continue
            # Preserve keys still must not contain known sensitive values
            for item in known_literals:
                if len(item.value) < 3:
                    continue
                if item.value[0].isalnum() and item.value[-1].isalnum():
                    pat = re.compile(
                        rf"(?<![A-Za-z0-9]){re.escape(item.value)}(?![A-Za-z0-9])",
                        re.IGNORECASE,
                    )
                else:
                    pat = re.compile(re.escape(item.value), re.IGNORECASE)
                if pat.search(text):
                    raise PrivacyVerificationError(
                        f"Post-sanitization verification failed at {path}: "
                        f"raw {item.category.value} value detected."
                    )

            # Ensure no regex/checksum PII remains (ignoring already issued tokens)
            stripped_tokens = _TOKEN_RE.sub(" ", text)
            residual_spans = detect_sensitive_spans(stripped_tokens, ())
            if residual_spans:
                cats = ", ".join(sorted({s.category.value for s in residual_spans}))
                raise PrivacyVerificationError(
                    f"Post-sanitization verification failed at {path}: "
                    f"unmasked PII pattern(s) detected ({cats})."
                )

        return SanitizationReport(
            verified=True,
            token_count=len(self._token_to_raw),
            findings_by_category=dict(sorted(self._issued_by_category.items())),
            tokens_issued=sorted(self._token_to_raw.keys()),
        )

    def _collect_string_leaves(
        self,
        value: Any,
        *,
        path: str,
        out: list[tuple[str, str]],
    ) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                self._collect_string_leaves(v, path=f"{path}.{k}", out=out)
        elif isinstance(value, list):
            for idx, item in enumerate(value):
                self._collect_string_leaves(item, path=f"{path}[{idx}]", out=out)
        elif isinstance(value, str):
            out.append((path, value))

    def restore_text(self, text: str) -> str:
        """Restore issued tokens in text back to their in-memory original values."""
        self._ensure_open()
        if not isinstance(text, str):
            raise PrivacyShieldError(f"Expected str for restoration, got {type(text).__name__}")

        def _replace(match: re.Match[str]) -> str:
            token = match.group(0)
            return self._token_to_raw.get(token, token)

        return _TOKEN_RE.sub(_replace, text)

    def restore_payload(self, payload: Any) -> Any:
        """Recursively restore issued tokens in a sanitized payload."""
        self._ensure_open()
        if isinstance(payload, dict):
            return {k: self.restore_payload(v) for k, v in payload.items()}
        if isinstance(payload, list):
            return [self.restore_payload(item) for item in payload]
        if isinstance(payload, tuple):
            return [self.restore_payload(item) for item in payload]
        if isinstance(payload, str):
            return self.restore_text(payload)
        return payload


class PrivacyShield:
    """Factory for creating execution-scoped in-memory PrivacySession instances."""

    def __init__(
        self,
        *,
        preserve_keys: frozenset[str] = DEFAULT_PRESERVE_KEYS,
        extra_values: Iterable[tuple[SensitiveCategory, str]] = (),
    ) -> None:
        self._preserve_keys = preserve_keys
        self._base_extra_values = list(extra_values)

    def open_session(
        self,
        *,
        vendors: Sequence[OdooVendor] = (),
        extra_values: Iterable[tuple[SensitiveCategory, str]] = (),
        additional_vendor_names: Iterable[str] = (),
    ) -> PrivacySession:
        """Open a fresh in-memory PrivacySession scoped to one workflow execution."""
        combined_extra = [*self._base_extra_values, *extra_values]
        known = collect_vendor_sensitive_values(
            vendors,
            extra_values=combined_extra,
            additional_vendor_names=additional_vendor_names,
        )
        return PrivacySession(known_values=known, preserve_keys=self._preserve_keys)
