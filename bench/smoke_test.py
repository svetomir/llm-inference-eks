# /// script
# requires-python = ">=3.11"
# dependencies = ["openai>=1.50"]
# ///
"""Streams one chat completion from vLLM and reports time to first token.

Needs a port-forward to the vLLM service and the API key (serving/README.md):

    uv run bench/smoke_test.py
"""

import os
import sys
import time

from openai import OpenAI

BASE_URL = os.environ.get("VLLM_BASE_URL", "http://localhost:8000/v1")
# Default: the model vLLM serves (each variant has its own name, such as qwen3-8b-fp8).
MODEL = os.environ.get("VLLM_MODEL")
PROMPT = "In two sentences, what problem does PagedAttention solve in LLM serving?"


def main() -> int:
    api_key = os.environ.get("VLLM_API_KEY")
    if not api_key:
        print("Set VLLM_API_KEY first (serving/README.md).", file=sys.stderr)
        return 1

    client = OpenAI(base_url=BASE_URL, api_key=api_key)
    model = MODEL or client.models.list().data[0].id
    start = time.perf_counter()
    first_token_at = None
    usage = None

    stream = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": PROMPT}],
        stream=True,
        stream_options={"include_usage": True},
        max_tokens=200,
        # Qwen3's recommended settings for non-thinking chat.
        temperature=0.7,
        top_p=0.8,
        extra_body={"top_k": 20, "chat_template_kwargs": {"enable_thinking": False}},
    )
    for chunk in stream:
        if chunk.choices and chunk.choices[0].delta.content:
            if first_token_at is None:
                first_token_at = time.perf_counter()
            print(chunk.choices[0].delta.content, end="", flush=True)
        if chunk.usage:
            usage = chunk.usage
    end = time.perf_counter()
    print()

    if first_token_at is None:
        print("No tokens received.", file=sys.stderr)
        return 1
    ttft = first_token_at - start
    print(f"\ntime to first token: {ttft * 1000:.0f} ms")
    if usage:
        decode_time = end - first_token_at
        rate = (usage.completion_tokens - 1) / decode_time if decode_time > 0 else 0.0
        print(f"output tokens: {usage.completion_tokens}, decode: {rate:.1f} tokens/s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
