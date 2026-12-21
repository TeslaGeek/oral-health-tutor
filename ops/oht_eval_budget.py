"""Conservatively meter synthetic OpenAI comparison requests in USD."""

from decimal import Decimal
import json
import re


# USD per million input/output tokens. Standard short-context rates as of
# 2026-12-19, with higher bounds for cache writes and legacy GPT-4o snapshots.
RATES = {
    "gpt-4o": (Decimal("5"), Decimal("15")),
    "gpt-4o-mini": (Decimal(".15"), Decimal(".60")),
    "gpt-5.1": (Decimal("1.25"), Decimal("10")),
    "gpt-6.1-terra": (Decimal("2.50"), Decimal("5")),
    "gpt-6.1-sol": (Decimal("5"), Decimal("10")),
}
MAX_BUDGET_USD = Decimal("3.00")


class BudgetStop(BaseException):
    """Stop the run even inside legacy provider retries that catch Exception."""


def rates(model):
    family = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model)
    if family not in RATES:
        raise BudgetStop(f"No pricing bound is registered for requested model {family}.")
    return RATES[family]


def priced(input_tokens, output_tokens, price):
    return (input_tokens * price[0] + output_tokens * price[1]) / 1_000_000


class CallBudget:
    def __init__(self, *, prior_total=Decimal(0), cap=MAX_BUDGET_USD):
        if not cap.is_finite() or not 0 < cap <= MAX_BUDGET_USD:
            raise ValueError("Invalid comparison cap.")
        if not prior_total.is_finite() or not 0 <= prior_total <= cap:
            raise ValueError("Prior comparison cost is outside the budget.")
        self.cap = cap
        self.total = prior_total
        self.max_reserved = prior_total
        self.requests = 0

    def reserve(self, kwargs):
        price = rates(kwargs["model"])
        output = kwargs.get("max_completion_tokens", kwargs.get("max_tokens"))
        if type(output) is not int or output <= 0 or kwargs.get("n", 1) != 1 or kwargs.get("tools"):
            raise BudgetStop("The request has no supported text-only completion bound.")
        # A UTF-8 byte upper-bounds user-visible tokenisation. Allow additional
        # headroom for Chat Completions formatting and its JSON mode.
        message_bytes = len(json.dumps(kwargs, ensure_ascii=False).encode("utf-8"))
        if message_bytes > 32_000:
            raise BudgetStop("The request exceeds the short synthetic prompt limit.")
        reserved = priced(message_bytes + 1024, output, price)
        if self.total + reserved > self.cap:
            raise BudgetStop(f"The next request would exceed the ${self.cap:.2f} comparison cap.")
        self.total += reserved
        self.max_reserved = max(self.max_reserved, self.total)
        self.requests += 1
        return reserved, price

    def settle(self, reservation, model, usage):
        reserved, requested_price = reservation
        if not usage:
            return reserved
        resolved_price = rates(model)
        price = tuple(max(a, b) for a, b in zip(requested_price, resolved_price))
        accounted = priced(usage.prompt_tokens, usage.completion_tokens, price)
        self.total += accounted - reserved
        if accounted > reserved or self.total > self.cap:
            raise BudgetStop("Provider usage exceeded the request bound. Comparison halted.")
        return accounted
