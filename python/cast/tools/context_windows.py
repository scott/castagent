"""Listed context windows. An id that is not here has no window.

The budget is half of the listed window. A similar name is not an entry.
OpenRouter ids keep the vendor prefix. Bare ids are what a direct provider
uses after one cast provider prefix is removed.
"""

from __future__ import annotations

from typing import Optional

# Tokens. Each value is that model's published context length.
CONTEXT_WINDOWS = {
    "anthropic/claude-opus-4.5": 200_000,
    "anthropic/claude-sonnet-4.6": 1_000_000,
    "openai/gpt-4o": 128_000,
    "openai/gpt-4o-mini": 128_000,
    "openai/gpt-4": 8191,
    "meta-llama/llama-4-scout": 1_310_720,
    "meta-llama/llama-4-maverick": 524_288,
    "meta-llama/llama-3.3-70b-instruct": 131_072,
    "meta-llama/llama-3.1-70b-instruct": 131_072,
    "meta-llama/llama-3.1-8b-instruct": 131_072,
    "minimax/minimax-m2.5": 65_536,
    "deepseek/deepseek-chat-v3-0324": 163_840,
    "deepseek/deepseek-chat": 163_840,
    "deepseek/deepseek-v3.2": 163_840,
    "deepseek/deepseek-v4.1-flash": 1_048_576,
    "mistralai/mistral-large": 128_000,
    "mistralai/mistral-nemo": 131_072,
    "cohere/command-r-plus-08-2024": 128_000,
    "cohere/command-r7b-12-2024": 128_000,
    "x-ai/grok-4.7": 500_000,
    "x-ai/grok-4.20": 2_000_000,
    "google/gemini-3.8-flash": 1_048_576,
    "google/gemini-3.1-pro-preview": 1_048_576,
    "moonshotai/kimi-k3": 1_048_576,
    "z-ai/glm-5.3-flash": 1_048_576,
    "gpt-4o": 128_000,
    "gpt-4o-mini": 128_000,
    "gpt-4": 8191,
    "claude-sonnet-5-5": 1_000_000,
    "claude-opus-5-5": 1_000_000,
    "claude-haiku-5-5": 1_000_000,
    "gemini-3.8-flash": 1_048_576,
    "gemini-3.1-pro-preview": 1_048_576,
    "grok-4.7": 500_000,
    "kimi-k3": 1_048_576,
    "deepseek-v4.1-flash": 1_048_576,
    "glm-5.3-flash": 1_048_576,
    "deepseek-v3.2": 163_840,
}

# One leading cast provider prefix. Vendor segments such as openai/ stay.
_CAST_PREFIXES = (
    "anthropic-api/",
    "digitalocean/",
    "opencode-go/",
    "openai-api/",
    "openrouter/",
    "bedrock/",
    "gemini/",
    "ollama/",
    "xai/",
)


def _without_cast_prefix(model_id: str) -> Optional[str]:
    """Drop one cast provider prefix. The longest matching prefix wins."""
    best = ""
    for prefix in _CAST_PREFIXES:
        if model_id.startswith(prefix) and len(prefix) > len(best):
            best = prefix
    if not best or len(model_id) <= len(best):
        return None
    return model_id[len(best):]


def window_for_model(model_id: Optional[str]) -> Optional[int]:
    """Listed window for this id, or None when the id is not listed.

    A prefixed id matches the longest listed id it ends with, after at most
    one cast provider prefix is removed. gpt-4 does not match gpt-4o.
    """
    if not isinstance(model_id, str):
        return None
    text = model_id.strip()
    if not text:
        return None
    candidates = [text]
    bare = _without_cast_prefix(text)
    if bare and bare not in candidates:
        candidates.append(bare)
    best_key = ""
    for candidate in candidates:
        if candidate in CONTEXT_WINDOWS and len(candidate) > len(best_key):
            best_key = candidate
        for key in CONTEXT_WINDOWS:
            if len(key) > len(best_key) and candidate.endswith("/" + key):
                best_key = key
    if not best_key:
        return None
    window = CONTEXT_WINDOWS[best_key]
    if isinstance(window, bool) or not isinstance(window, int) or window < 2:
        return None
    return window


def budget_for_model(model_id: Optional[str], fallback: int) -> int:
    """Half of a listed window. An unlisted model uses fallback."""
    window = window_for_model(model_id)
    if window is None:
        return fallback
    return window // 2
