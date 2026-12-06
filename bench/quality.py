# /// script
# requires-python = ">=3.11"
# dependencies = ["openai>=1.50"]
# ///
"""Quality check for quantized models: GSM8K math problems, scored by final answer.

Sends the first 250 problems of GSM8K's test set (pinned by commit and SHA-256) through
vLLM's chat API with thinking off and greedy decoding, and checks each final answer
against the reference. Every config sees the same problems, so --ref compares a config
with an earlier one problem by problem: answers it lost and answers it gained.

Writes every problem's result to bench/quality/<config>/<timestamp>.jsonl and appends
one summary row to bench/quality.csv. Needs a port-forward to the vLLM service and the
API key (serving/README.md):

    uv run bench/quality.py --config baseline-bf16
    uv run bench/quality.py --config fp8 --ref baseline-bf16
"""

import argparse
import asyncio
import csv
import hashlib
import json
import math
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from openai import AsyncOpenAI

# GSM8K's test set (1,319 problems), pinned so every run scores the same text.
GSM8K_URL = (
    "https://raw.githubusercontent.com/openai/grade-school-math/"
    "3101c7d5072418e28b9008a6636bde82a006892c/grade_school_math/data/test.jsonl"
)
GSM8K_SHA256 = "3730d312f6e3440559ace48831e51066acaca737f6eabec99bccb9e4b3c39d14"
# Qwen's recommended instruction for math problems.
INSTRUCTION = "Please reason step by step, and put your final answer within \\boxed{}."

HERE = Path(__file__).resolve().parent
SUMMARY = HERE / "quality.csv"
DETAILS = HERE / "quality"
COLUMNS = [
    "timestamp_utc", "config", "model", "problems", "correct", "accuracy", "truncated",
    "failed", "ref_config", "lost_vs_ref", "gained_vs_ref",
]
NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def load_problems(count: int) -> list[dict]:
    with urllib.request.urlopen(GSM8K_URL, timeout=30) as response:
        data = response.read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != GSM8K_SHA256:
        raise SystemExit(f"GSM8K download has SHA-256 {digest}, expected {GSM8K_SHA256}")
    rows = [json.loads(line) for line in data.decode().splitlines() if line.strip()]
    # The reference answer follows "####"; a few use thousands separators ("2,125").
    return [
        {"question": row["question"], "gold": row["answer"].split("####")[-1].strip().replace(",", "")}
        for row in rows[:count]
    ]


def last_boxed(text: str) -> str | None:
    """Contents of the last \\boxed{...}, with nested braces matched."""
    start = text.rfind("\\boxed{")
    if start < 0:
        return None
    open_at = start + len("\\boxed{") - 1
    depth = 0
    for i in range(open_at, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[open_at + 1 : i]
    return None


def extract_answer(text: str) -> str | None:
    """The number in the last \\boxed{}, else the last number in the text."""
    boxed = last_boxed(text)
    source = boxed if boxed is not None else text
    numbers = NUMBER.findall(source.replace(",", ""))
    if not numbers:
        return boxed.strip() if boxed else None
    # Inside the box the first number is the answer ("18 \text{ dollars}"); in free text
    # the last one is.
    return numbers[0] if boxed is not None else numbers[-1]


def is_correct(answer: str | None, gold: str) -> bool:
    try:
        return answer is not None and abs(float(answer) - float(gold)) < 1e-6
    except ValueError:
        return False


async def solve(client: AsyncOpenAI, model: str, index: int, problem: dict, max_tokens: int) -> dict:
    result = {"index": index, "gold": problem["gold"]}
    try:
        response = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": f"{problem['question']}\n{INSTRUCTION}"}],
            max_tokens=max_tokens,
            # Greedy, set explicitly: the model's generation_config.json overrides vLLM's
            # sampling defaults (docs/cold-start.md).
            temperature=0.0,
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )
    except Exception as error:  # noqa: BLE001 - count failures, keep the run going
        return {**result, "correct": False, "error": str(error)}
    choice = response.choices[0]
    text = choice.message.content or ""
    answer = extract_answer(text)
    return {
        **result,
        "answer": answer,
        "correct": is_correct(answer, problem["gold"]),
        "finish_reason": choice.finish_reason,
        "completion_tokens": response.usage.completion_tokens if response.usage else None,
        "response": text,
    }


def mcnemar_p(lost: int, gained: int) -> float:
    """Exact two-sided McNemar test: could the flips have split this way by chance?

    Greedy decoding in a batch isn't bit-exact, so even identical configs flip a few
    answers (two BF16 runs: 4 lost, 1 gained, p = 0.38). A small p means a real change.
    """
    flips = lost + gained
    if flips == 0:
        return 1.0
    tail = sum(math.comb(flips, k) for k in range(max(lost, gained), flips + 1)) / 2**flips
    return min(1.0, 2 * tail)


def latest_run(config: str) -> list[dict]:
    runs = sorted((DETAILS / config).glob("*.jsonl"))
    if not runs:
        raise SystemExit(f"No earlier quality run for --ref {config} in {DETAILS / config}")
    return [json.loads(line) for line in runs[-1].read_text().splitlines() if line.strip()]


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--config", required=True, help="label for this run, e.g. fp8")
    parser.add_argument("--ref", help="earlier config to compare with, e.g. baseline-bf16")
    parser.add_argument("--base-url", default=os.environ.get("VLLM_BASE_URL", "http://localhost:8000/v1"))
    parser.add_argument("--model", help="served model name; default: the one vLLM serves")
    parser.add_argument("--problems", type=int, default=250)
    parser.add_argument("--concurrency", type=int, default=32)
    parser.add_argument("--max-tokens", type=int, default=1024)
    args = parser.parse_args()

    api_key = os.environ.get("VLLM_API_KEY")
    if not api_key:
        print("Set VLLM_API_KEY first (serving/README.md).", file=sys.stderr)
        return 1
    # Read the reference before writing anything, so a typo fails fast.
    ref = {row["index"]: row for row in latest_run(args.ref)} if args.ref else None

    client = AsyncOpenAI(base_url=args.base_url, api_key=api_key, timeout=600)
    model = args.model or (await client.models.list()).data[0].id
    problems = load_problems(args.problems)
    if ref is not None and set(ref) != set(range(len(problems))):
        raise SystemExit(f"--ref {args.ref} scored {len(ref)} problems, this run {len(problems)}")
    print(f"{len(problems)} GSM8K problems on {model} at concurrency {args.concurrency}", flush=True)

    gate = asyncio.Semaphore(args.concurrency)

    async def bounded(index: int, problem: dict) -> dict:
        async with gate:
            return await solve(client, model, index, problem, args.max_tokens)

    results = await asyncio.gather(*(bounded(i, p) for i, p in enumerate(problems)))

    now = datetime.now(timezone.utc)
    out = DETAILS / args.config / f"{now:%Y%m%dT%H%M%SZ}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in results))

    correct = sum(r["correct"] for r in results)
    lost = [r["index"] for r in results if ref and ref[r["index"]]["correct"] and not r["correct"]]
    gained = [r["index"] for r in results if ref and r["correct"] and not ref[r["index"]]["correct"]]
    row = {
        "timestamp_utc": f"{now:%Y-%m-%dT%H:%M:%SZ}",
        "config": args.config,
        "model": model,
        "problems": len(results),
        "correct": correct,
        "accuracy": round(correct / len(results), 4),
        "truncated": sum(r.get("finish_reason") == "length" for r in results),
        "failed": sum("error" in r for r in results),
        "ref_config": args.ref or "",
        "lost_vs_ref": len(lost) if ref else "",
        "gained_vs_ref": len(gained) if ref else "",
    }
    new_file = not SUMMARY.exists()
    with SUMMARY.open("a", newline="") as summary:
        writer = csv.DictWriter(summary, fieldnames=COLUMNS, lineterminator="\n")
        if new_file:
            writer.writeheader()
        writer.writerow(row)

    print(f"accuracy {row['accuracy']:.1%} ({correct}/{len(results)}), "
          f"{row['truncated']} truncated, {row['failed']} failed")
    if ref:
        print(f"vs {args.ref}: lost {len(lost)} {lost}, gained {len(gained)} {gained}, "
              f"McNemar p = {mcnemar_p(len(lost), len(gained)):.2f}")
    print(f"wrote {out.relative_to(HERE.parent)} and a row in {SUMMARY.relative_to(HERE.parent)}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
