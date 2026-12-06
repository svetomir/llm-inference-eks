# /// script
# requires-python = ">=3.11"
# dependencies = ["openai>=1.50"]
# ///
"""Failure probe: steady traffic to vLLM while a GPU node is lost, one record per request.

Sends one streaming completion every 1/--rate seconds for --duration-s, whatever the
server is doing, with the load test's prompts (~400 tokens) and 256 output tokens. Meant
to run while a GPU instance is terminated (serving/README.md): the records show when
requests started failing, how many failed, and when they came back.

Runs in the cluster as serving/jobs/failure-probe.yaml and sends through the vllm
Service, so with two replicas traffic can move to the survivor. A port-forward from a
laptop would pin one pod and die with it.

Failures show as failures: the client doesn't retry, and the probe enforces its own
timeouts, independent of the openai library's HTTP stack: 5 s for a response to start (a
dead pod's address never answers) and 15 s between streamed chunks (a stream from a dead
node just stops). Latency counts from each request's scheduled send.

Prints a progress line every 10 s, then one PROBE line per request in send order (a
header first) and one SUMMARY line, in bench/failure.csv's column order.
"""

import argparse
import asyncio
import csv
import io
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone

from openai import AsyncOpenAI

from load_test import make_prompts, percentile

RESPONSE_TIMEOUT_S = 5.0  # until the response starts
CHUNK_TIMEOUT_S = 15.0  # between streamed chunks; normal gaps are tens of ms

SUMMARY_COLUMNS = [
    "timestamp_utc", "config", "model", "replicas", "scenario", "rate_per_s", "duration_s",
    "requests", "failed", "error_rate", "first_failure_s", "last_failure_s",
    "longest_outage_s", "recovery_s", "ttft_p50_ms", "ttft_p95_ms",
]
PROBE_COLUMNS = ["sent_utc", "offset_s", "ok", "error", "ttft_ms", "duration_ms"]


class NoResponse(Exception):
    """No response started within RESPONSE_TIMEOUT_S."""


class StreamStalled(Exception):
    """A started stream sent nothing for CHUNK_TIMEOUT_S."""


async def probe_request(client, model, prompt, output_tokens):
    """One streaming completion with the probe's timeouts; returns (first token, end, usage)."""
    try:
        stream = await asyncio.wait_for(
            client.completions.create(
                model=model,
                prompt=prompt,
                max_tokens=output_tokens,
                temperature=0.0,
                stream=True,
                stream_options={"include_usage": True},
                extra_body={"ignore_eos": True},
            ),
            RESPONSE_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        raise NoResponse() from None
    first = usage = None
    chunks = stream.__aiter__()
    while True:
        try:
            chunk = await asyncio.wait_for(chunks.__anext__(), CHUNK_TIMEOUT_S)
        except StopAsyncIteration:
            break
        except asyncio.TimeoutError:
            raise StreamStalled() from None
        if first is None and chunk.choices and chunk.choices[0].text:
            first = time.perf_counter()
        if chunk.usage:
            usage = chunk.usage
    return first, time.perf_counter(), usage


def describe(error: Exception) -> str:
    status = getattr(error, "status_code", None)
    return f"{type(error).__name__}{f' {status}' if status else ''}".replace(",", ";")


def summarize(records: list[dict], rate: float) -> dict:
    """Failure window from records in send order."""
    failed = [r for r in records if not r["ok"]]
    if not failed:
        first = last = longest = recovery = None
    else:
        first, last = failed[0]["offset_s"], failed[-1]["offset_s"]
        # Longest run of consecutive failed sends, as a span of time.
        longest, run_start = 0.0, None
        for r in records:
            if r["ok"]:
                run_start = None
                continue
            run_start = r["offset_s"] if run_start is None else run_start
            longest = max(longest, r["offset_s"] - run_start + 1 / rate)
        # From the first failure to the first success sent after the last failure.
        back = next((r["offset_s"] for r in records if r["ok"] and r["offset_s"] > last), None)
        recovery = round(back - first, 1) if back is not None else None
        longest = round(longest, 1)
    ttft = [r["ttft_ms"] for r in records if r["ok"]]
    return {
        "requests": len(records),
        "failed": len(failed),
        "error_rate": round(len(failed) / len(records), 4) if records else None,
        "first_failure_s": first,
        "last_failure_s": last,
        "longest_outage_s": longest,
        "recovery_s": recovery,
        "ttft_p50_ms": round(percentile(ttft, 50)) if ttft else None,
        "ttft_p95_ms": round(percentile(ttft, 95)) if ttft else None,
    }


async def run(client, model, prompts, rate, output_tokens, kill_at_s) -> list[dict]:
    began = time.perf_counter()
    began_utc = time.time()
    records: list[dict] = []

    async def send(index: int, prompt: str) -> None:
        offset = index / rate
        await asyncio.sleep(max(0.0, began + offset - time.perf_counter()))
        sent = began + offset
        record = {
            "sent_utc": datetime.fromtimestamp(began_utc + offset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:-4] + "Z",
            "offset_s": round(offset, 2),
        }
        try:
            first, end, usage = await probe_request(client, model, prompt, output_tokens)
        except Exception as error:  # noqa: BLE001 - every failure is data here
            record |= {"ok": False, "error": describe(error), "ttft_ms": None,
                       "duration_ms": round((time.perf_counter() - sent) * 1000)}
        else:
            complete = first is not None and usage is not None and usage.completion_tokens == output_tokens
            record |= {
                "ok": complete,
                "error": "" if complete else "IncompleteStream",
                "ttft_ms": round((first - sent) * 1000) if first is not None else None,
                "duration_ms": round((end - sent) * 1000),
            }
        records.append(record)

    async def report() -> None:
        hinted = False
        while True:
            await asyncio.sleep(10)
            elapsed = time.perf_counter() - began
            done = len(records)
            failed = sum(not r["ok"] for r in records)
            print(f"t+{elapsed:.0f}s: {min(len(prompts), int(elapsed * rate) + 1)} sent, "
                  f"{done - failed} ok, {failed} failed", flush=True)
            if not hinted and elapsed >= kill_at_s:
                print(f"t+{elapsed:.0f}s: terminate the GPU instance now (serving/README.md)", flush=True)
                hinted = True

    reporter = asyncio.create_task(report())
    await asyncio.gather(*(send(i, p) for i, p in enumerate(prompts)))
    reporter.cancel()
    return sorted(records, key=lambda r: r["offset_s"])


def csv_line(row: dict, columns: list[str]) -> str:
    line = io.StringIO()
    csv.DictWriter(line, fieldnames=columns, lineterminator="").writerow(row)
    return line.getvalue()


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base-url", default="http://vllm.serving:8000/v1")
    parser.add_argument("--model", help="served model name; default: the one vLLM serves")
    parser.add_argument("--config", required=True, help="label, e.g. awq-kv-fp8")
    parser.add_argument("--replicas", type=int, required=True, help="vLLM replicas during the test")
    parser.add_argument("--scenario", default="terminate-instance", help="what was done to the node")
    parser.add_argument("--rate", type=float, default=1.0, help="requests per second")
    parser.add_argument("--duration-s", type=float, default=900)
    parser.add_argument("--kill-at-s", type=float, default=120, help="when to print the terminate hint")
    parser.add_argument("--prompt-words", type=int, default=390, help="as in load_test.py")
    parser.add_argument("--output-tokens", type=int, default=256)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()

    api_key = os.environ.get("VLLM_API_KEY")
    if not api_key:
        print("VLLM_API_KEY is not set.", file=sys.stderr)
        return 1
    # No retries: each lost request counts. The client's own timeout is only a backstop
    # behind the probe's (probe_request).
    client = AsyncOpenAI(base_url=args.base_url, api_key=api_key, max_retries=0, timeout=120.0)
    model = args.model or (await client.models.list()).data[0].id
    count = round(args.rate * args.duration_s)
    prompts = make_prompts(count, args.prompt_words, seed=args.seed)
    print(f"target {args.base_url}, model {model}, {count} requests at {args.rate}/s "
          f"over {args.duration_s:.0f} s, {args.replicas} replica(s)", flush=True)

    started = datetime.now(timezone.utc)
    records = await run(client, model, prompts, args.rate, args.output_tokens, args.kill_at_s)

    print(f"PROBE,{','.join(PROBE_COLUMNS)}")
    for r in records:
        print(f"PROBE,{csv_line(r, PROBE_COLUMNS)}")
    errors = Counter(r["error"] for r in records if not r["ok"])
    stats = summarize(records, args.rate)
    row = {
        "timestamp_utc": f"{started:%Y-%m-%dT%H:%M:%SZ}",
        "config": args.config,
        "model": model,
        "replicas": args.replicas,
        "scenario": args.scenario,
        "rate_per_s": args.rate,
        "duration_s": args.duration_s,
        **stats,
    }
    print(f"{stats['failed']} of {stats['requests']} failed; first at t+{stats['first_failure_s']}s, "
          f"last at t+{stats['last_failure_s']}s, longest run {stats['longest_outage_s']} s, "
          f"recovered {stats['recovery_s']} s after the first failure; errors: {dict(errors)}", flush=True)
    print(f"SUMMARY,{csv_line(row, SUMMARY_COLUMNS)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
