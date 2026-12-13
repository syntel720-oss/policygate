"""Deterministic token-to-USD FinOps cost calculator per provider model."""

from __future__ import annotations

from dataclasses import dataclass

from app.auth.models import ChatMessage


@dataclass(frozen=True)
class ModelPrice:
    """USD per 1,000,000 input and output tokens."""

    input_per_1m: float
    output_per_1m: float


# Published USD per 1M token pricing rates (2025/2026 baseline).
MODEL_PRICING: dict[str, ModelPrice] = {
    # Anthropic Claude direct API
    "claude-haiku-4-5-20251001": ModelPrice(input_per_1m=1.00, output_per_1m=5.00),
    "claude-sonnet-4-6": ModelPrice(input_per_1m=3.00, output_per_1m=15.00),
    # Amazon Bedrock cross-region inference profiles
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": ModelPrice(
        input_per_1m=1.00,
        output_per_1m=5.00,
    ),
    "us.anthropic.claude-sonnet-4-6": ModelPrice(input_per_1m=3.00, output_per_1m=15.00),
    # OpenAI secondary failover models
    "gpt-4o-mini": ModelPrice(input_per_1m=0.15, output_per_1m=0.60),
    "gpt-4o": ModelPrice(input_per_1m=2.50, output_per_1m=10.00),
    # Deterministic local/CI mock tiers mirror Anthropic pricing for realistic FinOps benchmarks
    "mock-claude-haiku": ModelPrice(input_per_1m=1.00, output_per_1m=5.00),
    "mock-claude-sonnet": ModelPrice(input_per_1m=3.00, output_per_1m=15.00),
    "mock-gpt-4o-mini": ModelPrice(input_per_1m=0.15, output_per_1m=0.60),
    "mock-gpt-4o": ModelPrice(input_per_1m=2.50, output_per_1m=10.00),
}

_DEFAULT_PRICE = ModelPrice(input_per_1m=1.00, output_per_1m=5.00)


def calculate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Compute deterministic USD cost rounded to 8 decimal places."""
    price = MODEL_PRICING.get(model, _DEFAULT_PRICE)
    input_cost = (max(0, prompt_tokens) / 1_000_000.0) * price.input_per_1m
    output_cost = (max(0, completion_tokens) / 1_000_000.0) * price.output_per_1m
    return round(input_cost + output_cost, 8)


def estimate_prompt_tokens(messages: list[ChatMessage]) -> int:
    """Deterministic lightweight token estimator (~4 chars per token + role framing)."""
    total_chars = sum(len(m.content) + len(m.role) + 8 for m in messages)
    return max(1, (total_chars + 3) // 4)
