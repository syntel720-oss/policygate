"""Inbound PII and secret redaction middleware/service (never logs raw PII)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.auth.models import ChatMessage

_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?1[-.\s]?)?(?:\(\d{3}\)|\d{3})[-.\s]\d{3}[-.\s]\d{4}(?!\d)"
)
_AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA)[0-9A-Z]{16}\b")
_API_TOKEN_RE = re.compile(
    r"(?:\bBearer\s+[A-Za-z0-9._\-]{16,}\b|"
    r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,}\b|"
    r"\bgh[pousr]_[A-Za-z0-9]{20,}\b|"
    r"\bpg_[a-z0-9_-]+\.[A-Za-z0-9_\-]{16,}\b)"
)
_CREDIT_CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")


def _passes_luhn(raw_digits: str) -> bool:
    """Validate candidate credit card numbers using Luhn's algorithm to avoid false positives."""
    digits = [int(ch) for ch in raw_digits if ch.isdigit()]
    if not (13 <= len(digits) <= 19):
        return False
    checksum = 0
    parity = len(digits) % 2
    for idx, digit in enumerate(digits):
        if idx % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        checksum += digit
    return checksum % 10 == 0


@dataclass(frozen=True)
class RedactionResult:
    """Audit-safe summary of inbound PII/secret redactions."""

    pii_redacted: bool
    redaction_types: list[str] = field(default_factory=list)
    total_redactions: int = 0


def redact_text(text: str) -> tuple[str, list[str], int]:
    """Redact sensitive PII and secrets from a single string."""
    found_types: set[str] = set()
    total = 0
    out = text

    # Run specific secret patterns before generic numeric patterns.
    patterns: list[tuple[str, re.Pattern[str], str]] = [
        ("aws_key", _AWS_KEY_RE, "[REDACTED_AWS_KEY]"),
        ("api_token", _API_TOKEN_RE, "[REDACTED_API_TOKEN]"),
        ("email", _EMAIL_RE, "[REDACTED_EMAIL]"),
        ("ssn", _SSN_RE, "[REDACTED_SSN]"),
        ("phone", _PHONE_RE, "[REDACTED_PHONE]"),
    ]
    for kind, pattern, replacement in patterns:
        out, count = pattern.subn(replacement, out)
        if count > 0:
            found_types.add(kind)
            total += count

    # Credit card detection with Luhn validation
    def _replace_cc(match: re.Match[str]) -> str:
        nonlocal total
        candidate = match.group(0)
        if _passes_luhn(candidate):
            found_types.add("credit_card")
            total += 1
            return "[REDACTED_CREDIT_CARD]"
        return candidate

    out = _CREDIT_CARD_RE.sub(_replace_cc, out)
    return out, sorted(found_types), total


def redact_messages(messages: list[ChatMessage]) -> tuple[list[ChatMessage], RedactionResult]:
    """Redact PII and secrets across all messages in a chat completion request."""
    redacted_msgs: list[ChatMessage] = []
    all_types: set[str] = set()
    total_count = 0

    for msg in messages:
        clean_content, kinds, count = redact_text(msg.content)
        all_types.update(kinds)
        total_count += count
        redacted_msgs.append(ChatMessage(role=msg.role, content=clean_content))

    return (
        redacted_msgs,
        RedactionResult(
            pii_redacted=total_count > 0,
            redaction_types=sorted(all_types),
            total_redactions=total_count,
        ),
    )
