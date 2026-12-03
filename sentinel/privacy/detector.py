"""Deterministic PII detector using known Odoo vendor data and regex/checksum rules."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from sentinel.models.odoo import OdooVendor
from sentinel.privacy.models import PrivacyDetectionError, SensitiveCategory

_CATEGORY_PRIORITY: dict[SensitiveCategory, int] = {
    SensitiveCategory.EMAIL: 1,
    SensitiveCategory.IBAN: 2,
    SensitiveCategory.BANK_ACCOUNT: 3,
    SensitiveCategory.TAX_ID: 4,
    SensitiveCategory.PHONE: 5,
    SensitiveCategory.VENDOR_NAME: 6,
    SensitiveCategory.CUSTOM_SECRET: 7,
}

# Email addresses
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")

# IBAN candidate: 2 country letters + 2 check digits + 11..30 alphanumeric (with optional spaces)
_IBAN_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){2,7}(?:[ ]?[A-Z0-9]{1,4})?(?![A-Za-z0-9])",
    re.IGNORECASE,
)

# Labeled bank account / routing / SWIFT / BIC identifiers
_LABELED_BANK_RE = re.compile(
    r"(?i)\b(?:BANK\s*(?:ACCOUNT|ACCT)|ACCOUNT\s*(?:NO|NUMBER|#)|"
    r"ROUTING(?:\s*(?:NO|NUMBER))?|ABA|SORT\s*CODE|SWIFT|BIC)"
    r"\s*[:=#\-]?\s*([A-Z0-9][A-Z0-9\- ]{4,30}[A-Z0-9])"
)

# Labeled tax IDs (VAT, TIN, EIN, GST, ABN, etc.)
_LABELED_TAX_RE = re.compile(
    r"(?i)\b(?:VAT(?:\s*(?:ID|NO|NUMBER))?|TAX\s*ID|TIN|EIN|GST|ABN|NIF|SIRET)"
    r"\s*[:=#\-]?\s*([A-Z0-9][A-Z0-9\-]{4,20})"
)

# Standalone structured tax IDs: US EIN (XX-XXXXXXX) or EU/US VAT-style (CC + 8-12 alnum)
_US_EIN_RE = re.compile(r"(?<![\d\-])\d{2}-\d{7}(?![\d\-])")
_VAT_ID_RE = re.compile(
    r"\b(?:AT|BE|BG|CY|CZ|DE|DK|EE|EL|ES|FI|FR|GB|HR|HU|IE|IT|LT|LU|LV|MT|NL|PL|PT|RO|SE|SI|SK|US)"
    r"[A-Z0-9]{8,12}\b"
)

# Phone numbers (require country prefix, parens, or >=2 separators to avoid dates & decimals)
_PHONE_RE = re.compile(
    r"(?<!\d)(?<!\d\.)(?:"
    r"\+\d{1,3}[\s.\-]?(?:\(\d{1,4}\)[\s.\-]?|\d{1,4}[\s.\-])\d{2,4}[\s.\-]?\d{2,4}(?:[\s.\-]?\d{2,4})?"
    r"|"
    r"\(\d{3}\)[\s.\-]?\d{3}[\s.\-]?\d{4}"
    r"|"
    r"(?<!\d{4}-)\b\d{3}[\s.\-]\d{3}[\s.\-]\d{4}\b"
    r")(?!\.\d)(?![\d])"
)

_ISO_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class DetectedSpan:
    """In-memory span detected inside a text string (never persisted)."""

    start: int
    end: int
    category: SensitiveCategory
    raw_value: str
    source: str


def is_valid_iban(candidate: str) -> bool:
    """Validate an IBAN string using ISO 13616 MOD-97 checksum."""
    compact = re.sub(r"\s+", "", candidate).upper()
    if len(compact) < 15 or len(compact) > 34:
        return False
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]+", compact):
        return False
    rearranged = compact[4:] + compact[:4]
    numeric_str = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in rearranged)
    remainder = 0
    for ch in numeric_str:
        remainder = (remainder * 10 + int(ch)) % 97
    return remainder == 1


@dataclass(frozen=True)
class KnownSensitiveValue:
    """Authoritative sensitive literal registered from Odoo vendor records or config."""

    category: SensitiveCategory
    value: str
    source: str = "known_vendor"


def collect_vendor_sensitive_values(
    vendors: Sequence[OdooVendor] = (),
    *,
    extra_values: Iterable[tuple[SensitiveCategory, str]] = (),
    additional_vendor_names: Iterable[str] = (),
) -> list[KnownSensitiveValue]:
    """Extract deduplicated sensitive literals from OdooVendor records and config."""
    entries: list[KnownSensitiveValue] = []
    seen: set[tuple[SensitiveCategory, str]] = set()

    def _add(category: SensitiveCategory, raw: str | None, source: str) -> None:
        if raw is None:
            return
        if not isinstance(raw, str):
            raise PrivacyDetectionError(
                f"Expected string for {category.value}, got {type(raw).__name__}"
            )
        cleaned = raw.strip()
        if len(cleaned) < 2:
            return
        key = (category, cleaned.casefold())
        if key not in seen:
            seen.add(key)
            entries.append(KnownSensitiveValue(category=category, value=cleaned, source=source))

    for vendor in vendors:
        _add(SensitiveCategory.VENDOR_NAME, vendor.name, "known_vendor")
        _add(SensitiveCategory.EMAIL, vendor.email, "known_vendor")
        _add(SensitiveCategory.PHONE, vendor.phone, "known_vendor")
        _add(SensitiveCategory.TAX_ID, vendor.vat, "known_vendor")

    for name in additional_vendor_names:
        _add(SensitiveCategory.VENDOR_NAME, name, "known_vendor")

    for category, value in extra_values:
        _add(category, value, "custom")

    return entries


def _find_known_literal_spans(
    text: str,
    known_values: Sequence[KnownSensitiveValue],
) -> list[DetectedSpan]:
    spans: list[DetectedSpan] = []
    for item in known_values:
        escaped = re.escape(item.value)
        if item.value[0].isalnum() and item.value[-1].isalnum():
            pattern = re.compile(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])", re.IGNORECASE)
        else:
            pattern = re.compile(escaped, re.IGNORECASE)
        for match in pattern.finditer(text):
            spans.append(
                DetectedSpan(
                    start=match.start(),
                    end=match.end(),
                    category=item.category,
                    raw_value=match.group(0),
                    source=item.source,
                )
            )
    return spans


def _find_pattern_spans(text: str) -> list[DetectedSpan]:
    spans: list[DetectedSpan] = []

    for match in _EMAIL_RE.finditer(text):
        spans.append(
            DetectedSpan(
                start=match.start(),
                end=match.end(),
                category=SensitiveCategory.EMAIL,
                raw_value=match.group(0),
                source="pattern",
            )
        )

    for match in _IBAN_RE.finditer(text):
        candidate = match.group(0).strip()
        if is_valid_iban(candidate):
            spans.append(
                DetectedSpan(
                    start=match.start(),
                    end=match.end(),
                    category=SensitiveCategory.IBAN,
                    raw_value=candidate,
                    source="pattern",
                )
            )

    for match in _LABELED_BANK_RE.finditer(text):
        val = match.group(1).strip()
        cat = SensitiveCategory.IBAN if is_valid_iban(val) else SensitiveCategory.BANK_ACCOUNT
        spans.append(
            DetectedSpan(
                start=match.start(1),
                end=match.start(1) + len(val),
                category=cat,
                raw_value=val,
                source="pattern",
            )
        )

    for match in _LABELED_TAX_RE.finditer(text):
        val = match.group(1).strip()
        spans.append(
            DetectedSpan(
                start=match.start(1),
                end=match.start(1) + len(val),
                category=SensitiveCategory.TAX_ID,
                raw_value=val,
                source="pattern",
            )
        )

    for match in _US_EIN_RE.finditer(text):
        spans.append(
            DetectedSpan(
                start=match.start(),
                end=match.end(),
                category=SensitiveCategory.TAX_ID,
                raw_value=match.group(0),
                source="pattern",
            )
        )

    for match in _VAT_ID_RE.finditer(text):
        val = match.group(0)
        if not is_valid_iban(val):
            spans.append(
                DetectedSpan(
                    start=match.start(),
                    end=match.end(),
                    category=SensitiveCategory.TAX_ID,
                    raw_value=val,
                    source="pattern",
                )
            )

    for match in _PHONE_RE.finditer(text):
        val = match.group(0).strip()
        digits = re.sub(r"\D", "", val)
        if _ISO_DATE_PREFIX_RE.fullmatch(val):
            continue
        if 7 <= len(digits) <= 15:
            spans.append(
                DetectedSpan(
                    start=match.start(),
                    end=match.end(),
                    category=SensitiveCategory.PHONE,
                    raw_value=val,
                    source="pattern",
                )
            )

    return spans


def resolve_overlapping_spans(spans: Sequence[DetectedSpan]) -> list[DetectedSpan]:
    """Select non-overlapping spans preferring longer matches, then earlier offset."""
    ordered = sorted(
        spans,
        key=lambda s: (-(s.end - s.start), s.start, _CATEGORY_PRIORITY[s.category]),
    )
    accepted: list[DetectedSpan] = []
    for candidate in ordered:
        if candidate.start >= candidate.end:
            continue
        overlaps = any(
            not (candidate.end <= existing.start or candidate.start >= existing.end)
            for existing in accepted
        )
        if not overlaps:
            accepted.append(candidate)
    return sorted(accepted, key=lambda s: s.start)


def detect_sensitive_spans(
    text: str,
    known_values: Sequence[KnownSensitiveValue] = (),
) -> list[DetectedSpan]:
    """Detect sensitive spans in text using known literals first and deterministic patterns."""
    if not isinstance(text, str):
        raise PrivacyDetectionError(f"Expected str for PII detection, got {type(text).__name__}")
    if not text:
        return []

    raw_spans = [
        *_find_known_literal_spans(text, known_values),
        *_find_pattern_spans(text),
    ]
    return resolve_overlapping_spans(raw_spans)
