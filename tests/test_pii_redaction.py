"""Tests for inbound PII & secret redaction accuracy and zero-PII audit logs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.middleware.pii_redactor import redact_text


def test_redact_text_covers_all_sensitive_patterns() -> None:
    raw = (
        "Customer SSN 123-45-6789, email alice.smith@example.com, "
        "phone (404) 555-0199, AWS key AKIAIOSFODNN7EXAMPLE, "
        "OpenAI token sk-proj-abcdefghijklmnopqrstuvwxyz1234, "
        "card 4532-0151-1283-0366, and safe order ID 9999888877776661."
    )
    cleaned, types, count = redact_text(raw)
    assert "123-45-6789" not in cleaned
    assert "alice.smith@example.com" not in cleaned
    assert "(404) 555-0199" not in cleaned
    assert "AKIAIOSFODNN7EXAMPLE" not in cleaned
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz1234" not in cleaned
    assert "4532-0151-1283-0366" not in cleaned
    # Non-Luhn 16-digit order ID should NOT be falsely redacted
    assert "9999888877776661" in cleaned

    assert "[REDACTED_SSN]" in cleaned
    assert "[REDACTED_EMAIL]" in cleaned
    assert "[REDACTED_PHONE]" in cleaned
    assert "[REDACTED_AWS_KEY]" in cleaned
    assert "[REDACTED_API_TOKEN]" in cleaned
    assert "[REDACTED_CREDIT_CARD]" in cleaned
    assert set(types) == {"ssn", "email", "phone", "aws_key", "api_token", "credit_card"}
    assert count == 6


@pytest.mark.asyncio
async def test_gateway_redacts_before_llm_and_records_audit_metadata_without_raw_pii(
    client: httpx.AsyncClient,
    test_settings: Any,
    tenant_alpha: dict[str, Any],
) -> None:
    secret_ssn = "987-65-4321"
    secret_email = "cfo@acme-corp.example"
    secret_aws = "AKIA1234567890ABCDEF"

    resp = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant_alpha['jwt']}"},
        json={
            "model_tier": "fast",
            "messages": [
                {
                    "role": "user",
                    "content": (
                        f"Summarize incident for {secret_email} with SSN {secret_ssn} "
                        f"and leaked key {secret_aws}."
                    ),
                }
            ],
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["pii_redacted"] is True
    assert set(body["redaction_types"]) == {"aws_key", "email", "ssn"}

    # Upstream mock echoes back what it received -> raw PII must never reach upstream!
    assert secret_ssn not in body["content"]
    assert secret_email not in body["content"]
    assert secret_aws not in body["content"]
    assert "[REDACTED_SSN]" in body["content"]
    assert "[REDACTED_EMAIL]" in body["content"]
    assert "[REDACTED_AWS_KEY]" in body["content"]

    # Verify persisted immutable audit log contains redaction metadata and ZERO raw PII
    audit_files = list(Path(test_settings.local_audit_dir).rglob("audit.jsonl"))
    assert len(audit_files) == 1
    raw_log = audit_files[0].read_text(encoding="utf-8")
    assert secret_ssn not in raw_log
    assert secret_email not in raw_log
    assert secret_aws not in raw_log

    record = json.loads(raw_log.strip().splitlines()[-1])
    assert record["tenant_id"] == "alpha"
    assert record["pii_redacted"] is True
    assert set(record["redaction_types"]) == {"aws_key", "email", "ssn"}
