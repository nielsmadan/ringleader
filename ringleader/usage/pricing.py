from __future__ import annotations

from .base import UsageRecord

# USD per token: (input, output, cache_write, cache_read)
PRICES = {
    "opus": (5 / 1e6, 25 / 1e6, 6.25 / 1e6, 0.5 / 1e6),
    "sonnet": (3 / 1e6, 15 / 1e6, 3.75 / 1e6, 0.3 / 1e6),
    "haiku": (1 / 1e6, 5 / 1e6, 1.25 / 1e6, 0.1 / 1e6),
    "fable": (10 / 1e6, 50 / 1e6, 12.5 / 1e6, 1.0 / 1e6),
    "gpt-6-astra": (10 / 1e6, 50 / 1e6, 12.5 / 1e6, 1.0 / 1e6),
    "gpt-6.2-astra": (8 / 1e6, 40 / 1e6, 10.0 / 1e6, 0.4 / 1e6),
    "gpt-6-sol": (2 / 1e6, 10 / 1e6, 2.5 / 1e6, 0.2 / 1e6),
    "gpt-6.1-sol": (2 / 1e6, 10 / 1e6, 2.5 / 1e6, 0.1 / 1e6),
    "gpt-6.1-terra": (1 / 1e6, 5 / 1e6, 1.25 / 1e6, 0.05 / 1e6),
    "gpt-6-luna": (0.1 / 1e6, 0.5 / 1e6, 0.125 / 1e6, 0.01 / 1e6),
    "gemini-4-argon": (4 / 1e6, 20 / 1e6, 4 / 1e6, 0.2 / 1e6),
    "gemini-4-neon": (3 / 1e6, 15 / 1e6, 3 / 1e6, 0.15 / 1e6),
    "gemini-helium": (1.5 / 1e6, 7.5 / 1e6, 1.5 / 1e6, 0.075 / 1e6),
    "gemini-4-hydrogen": (1.5 / 1e6, 7.5 / 1e6, 1.5 / 1e6, 0.075 / 1e6),
    "muse-wonder": (4 / 1e6, 20 / 1e6, 4 / 1e6, 0.2 / 1e6),
}


CACHE_WRITE_1H_MULTIPLIER = 2

_CLAUDE_FAMILIES = frozenset({"opus", "sonnet", "haiku", "fable"})
_MODEL_ALIASES: dict[str, str] = {
    "gpt-6.3-astra": "gpt-6.2-astra",
    "gpt-6.2-sol": "gpt-6.1-sol",
    "gemini-4-carbon": "gemini-4-argon",
}
_PREFIX_FAMILIES: tuple[tuple[str, str], ...] = tuple(
    sorted(
        (
            *((k, k) for k in PRICES if k not in _CLAUDE_FAMILIES),
            *_MODEL_ALIASES.items(),
        ),
        key=lambda item: -len(item[0]),
    )
)


def _strip_provider(model: str) -> str:
    bare = model.rsplit("/", 1)[-1]
    return bare.split(":", 1)[0].lower()


def model_family(model: str | None) -> str | None:
    m = _strip_provider(model or "")
    if m in PRICES:
        return m
    if m == "mythos":
        return "fable"
    if "claude" in m:
        if "fable" in m or "mythos" in m:
            return "fable"
        for fam in ("opus", "haiku"):
            if fam in m:
                return fam
        return "sonnet"
    for prefix, family in _PREFIX_FAMILIES:
        if m == prefix or m.startswith((f"{prefix}-", f"{prefix}.")):
            return family
    return None


# a router bills its own units, so the model vendor's list price says nothing about what
# the session cost: droid on claude-opus-5 is spent Factory credits, not Anthropic dollars,
# and devin bills Cognition ACUs
ROUTED_PROVIDERS = frozenset({"factory", "devin"})


def estimate(rec: UsageRecord) -> float | None:
    if rec.cost is not None:
        return rec.cost
    if rec.provider in ROUTED_PROVIDERS:
        return None
    fam = model_family(rec.model)
    if fam is None:
        return None
    inp, out, cw, cr = PRICES[fam]
    one_hour = min(rec.cache_write_1h, rec.cache_write)
    return (
        rec.input * inp
        + rec.output * out
        + one_hour * inp * CACHE_WRITE_1H_MULTIPLIER
        + (rec.cache_write - one_hour) * cw
        + rec.cache_read * cr
    )
