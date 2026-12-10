"""AI models with a provider-guaranteed zero token price.

Keep this allowlist deliberately small. OpenRouter documents ``openrouter/free``
as routing only to free models and shows zero prompt/completion pricing.
"""
from __future__ import annotations


ZERO_COST_MODEL_PAIRS = frozenset({("openrouter", "openrouter/free")})


def is_known_zero_cost_model(provider: str, model: str) -> bool:
    """Return whether this exact provider/model pair has guaranteed $0 pricing."""
    return (str(provider or "").strip().lower(), str(model or "").strip()) in ZERO_COST_MODEL_PAIRS
