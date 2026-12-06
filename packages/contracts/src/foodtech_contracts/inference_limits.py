"""Shared output ceilings for generation and external cost reservation."""

MAX_OPENAI_OUTPUT_TOKENS = 512
MAX_OLLAMA_OUTPUT_TOKENS = 512


def external_output_tokens(provider: str) -> int:
    return MAX_OPENAI_OUTPUT_TOKENS if provider == "openai" else 128
