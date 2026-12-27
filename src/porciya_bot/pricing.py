"""Claude API list prices, to turn token counts into an estimated cost.

From https://platform.claude.com/docs/en/about-claude/pricing (checked 2026-12-27). Update
the table when prices or the MODEL_* settings change: a call to a model that isn't here is
stored without a cost, and the admin reports say how many there were.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Price:
    """USD per million tokens. Cache writes are the 5-minute ones, the only kind used."""

    input: float
    cache_write: float
    cache_read: float
    output: float


PRICES = {
    "claude-fable-5-2": Price(8, 10, 0.20, 40),
    "claude-opus-5-6": Price(4, 5, 0.20, 20),
    "claude-opus-5-5": Price(4, 5, 0.20, 20),
    "claude-opus-5": Price(5, 6.25, 0.50, 25),
    "claude-opus-4-8": Price(5, 6.25, 0.50, 25),
    "claude-sonnet-5-6": Price(2, 2.50, 0.10, 10),
    "claude-sonnet-5-5": Price(2, 2.50, 0.10, 10),
    "claude-sonnet-5": Price(2, 2.50, 0.20, 10),
    "claude-sonnet-4-6": Price(3, 3.75, 0.30, 15),
    "claude-haiku-5-5": Price(0.10, 0.125, 0.01, 0.50),
    "claude-haiku-4-5": Price(1, 1.25, 0.10, 5),
}
# Haiku 5.5 costs more for the whole request when its prompt (cache included) is over this.
LONG_PROMPT_TOKENS = 100_000
LONG_PROMPT_PRICES = {"claude-haiku-5-5": Price(0.50, 0.625, 0.05, 2.50)}


def cost_usd(
    model: str, *, input_tokens: int, output_tokens: int, cache_read: int, cache_write: int
) -> float | None:
    """The estimated cost of one call; None for a model without a known price."""
    name = re.sub(r"-\d{8}$", "", model)  # a dated snapshot costs the same
    price = PRICES.get(name)
    if price is None:
        return None
    if output_tokens == 0:
        # Declined before any output: usually not billed, though its tokens are reported.
        return 0.0
    if input_tokens + cache_read + cache_write > LONG_PROMPT_TOKENS:
        price = LONG_PROMPT_PRICES.get(name, price)
    return (
        input_tokens * price.input
        + cache_write * price.cache_write
        + cache_read * price.cache_read
        + output_tokens * price.output
    ) / 1_000_000
