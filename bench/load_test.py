# /// script
# requires-python = ">=3.11"
# dependencies = ["openai>=1.50"]
# ///
"""Load test for the serving engine: a fixed synthetic prompt set at several concurrency levels.

At each level it keeps N streaming completion requests in flight until the level's
requests are done. Every request has a ~400-token prompt and generates exactly 256
tokens (ignore_eos), so runs are comparable. Prompts are random words from a fixed
seed: the same set every run, and no two share a prefix, so prefix caching can't
inflate the numbers.

Measured on the client: time to first token, time per output token, request and
output-token throughput. Cost per 1M output tokens = price per hour of the GPU node
the engine runs on / output tokens per hour x 1,000,000, with the price from OpenCost
(through Prometheus).

Runs in the cluster as serving/jobs/load-test.yaml (see serving/README.md). Prints
one RESULT line per level, in bench/results.csv's column order.

With --rates it runs the SLO test instead (serving/jobs/slo-test.yaml). The sweep
starts N requests at once, so its TTFT measures a burst; real traffic arrives spread
out. Here requests arrive at random, as a Poisson process at each rate (requests/s)
for --duration-s, from a fixed seed, whether or not the server keeps up. Latency counts
from each request's scheduled arrival, and requests arriving in the first --warmup-s
are left out of the stats. It stops raising the rate once TTFT p95 passes
--stop-ttft-ms. Prints one SLO line per rate, in bench/slo.csv's column order. A
config is judged on the load each rate's sample actually delivered (AGENTS.md).

--workload shared-prefix (weekend 4, for prefix caching) puts the same ~1,000-token
block, from its own fixed seed, in front of every prompt, like a long system prompt.
The default workload, random, is unchanged. Label such runs <config>@shared-prefix:
the CSVs have no workload column, and prompt_tokens shows the longer prompts.

--engine sglang (the SGLang stretch) sends the same requests to the sglang Service and
prices the node SGLang runs on. The default, vllm, is unchanged. The CSVs have no engine
column either, so the config label names it (sglang-awq-kv-fp8).
"""

import argparse
import asyncio
import csv
import io
import itertools
import json
import math
import os
import random
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from openai import AsyncOpenAI

COLUMNS = [
    "timestamp_utc", "config", "model", "instance_type", "capacity_type", "usd_per_hour",
    "concurrency", "requests", "failed", "prompt_tokens", "output_tokens", "duration_s",
    "requests_per_s", "output_tokens_per_s", "ttft_p50_ms", "ttft_p95_ms", "tpot_p50_ms",
    "usd_per_1m_output_tokens",
]
SLO_COLUMNS = [
    "timestamp_utc", "config", "model", "instance_type", "capacity_type", "usd_per_hour",
    "rate_per_s", "requests", "measured", "failed", "prompt_tokens", "output_tokens",
    "duration_s", "output_tokens_per_s", "ttft_p50_ms", "ttft_p95_ms", "tpot_p50_ms",
    "tpot_p95_ms", "meets_slo", "usd_per_1m_output_tokens",
]
# Mixed workload only (bench/mixed.csv): one row per sweep level or SLO-test rate.
MIXED_COLUMNS = [
    "timestamp_utc", "config", "model", "test", "level", "delivered_per_s", "requests",
    "long_requests", "ttft_p95_short_ms", "ttft_p95_long_ms", "itl_p50_ms", "itl_p99_ms",
    "itl_max_ms",
]

WORDS = (
    "time year people way day man thing woman life child world school state family "
    "student group country problem hand part place case week company system program "
    "question work government number night point home water room mother area money "
    "story fact month lot right study book eye job word business issue side kind head "
    "house service friend father power hour game line end member law car city community "
    "name president team minute idea kid body information back parent face others level "
    "office door health person art war history party result change morning reason "
    "research girl guy moment air teacher force education foot boy age policy process "
    "music market sense nation plan college interest death experience effect use class "
    "control care field development role effort rate heart drug show leader light voice"
).split()


def make_prompts(count: int, words: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    return [
        "Continue this text: " + " ".join(rng.choice(WORDS) for _ in range(words))
        for _ in range(count)
    ]


# The shared-prefix workload's block has its own seed, so it's the same in every run and
# independent of the per-request text.
PREFIX_SEED = 1234


def make_shared_prefix(words: int) -> str:
    rng = random.Random(PREFIX_SEED)
    return "Reference notes: " + " ".join(rng.choice(WORDS) for _ in range(words)) + "\n\n"


LONG_EVERY = 10  # mixed workload: every 10th prompt is long


def is_long(args, index: int) -> bool:
    return args.workload == "mixed" and index % LONG_EVERY == LONG_EVERY - 1


def build_prompts(count: int, args, seed: int) -> list[str]:
    """The workload's prompts; for the default workload, exactly make_prompts'."""
    prompts = make_prompts(count, args.prompt_words, seed=seed)
    if args.workload == "shared-prefix":
        prefix = make_shared_prefix(args.prefix_words)
        prompts = [prefix + p for p in prompts]
    elif args.workload == "mixed":
        # Long prompts from their own seed, swapped in at fixed positions, so every run
        # sends the same ones in the same places.
        long_prompts = make_prompts(count // LONG_EVERY + 1, args.long_words, seed=seed + 50_000)
        prompts = [long_prompts[i // LONG_EVERY] if is_long(args, i) else p for i, p in enumerate(prompts)]
    return prompts


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)]


def prometheus(url: str, query: str) -> list[dict]:
    full = f"{url}/api/v1/query?{urllib.parse.urlencode({'query': query})}"
    with urllib.request.urlopen(full, timeout=10) as response:
        return json.load(response)["data"]["result"]


def gpu_node_price(url: str, engine: str) -> tuple[str, str, float | None]:
    """(instance type, capacity type, $/hour) of the node the engine runs on, from OpenCost."""
    try:
        # Only pods on a node: a replica KEDA added that's still Pending has node="".
        pods = prometheus(url, f'kube_pod_info{{namespace="serving", pod=~"{engine}-.*", node!=""}}')
        node = pods[0]["metric"]["node"]
        cost = prometheus(url, f'node_total_hourly_cost{{node="{node}"}}')[0]
        spot = prometheus(url, f'kubecost_node_is_spot{{node="{node}"}}')
        capacity = "spot" if spot and float(spot[0]["value"][1]) == 1 else "on-demand"
        return cost["metric"].get("instance_type", "unknown"), capacity, float(cost["value"][1])
    except Exception as error:  # noqa: BLE001 - cost is optional; latency results still count
        print(f"warning: no node price from Prometheus ({error}); cost left blank", file=sys.stderr)
        return "unknown", "unknown", None


async def one_request(client: AsyncOpenAI, model: str, prompt: str, output_tokens: int):
    """Returns (start, first token, end, usage, gaps between streamed tokens in ms)."""
    start = time.perf_counter()
    first = last = None
    usage = None
    gaps = []
    stream = await client.completions.create(
        model=model,
        prompt=prompt,
        max_tokens=output_tokens,
        temperature=0.0,
        stream=True,
        stream_options={"include_usage": True},
        extra_body={"ignore_eos": True},
    )
    async for chunk in stream:
        if chunk.choices and chunk.choices[0].text:
            now = time.perf_counter()
            if first is None:
                first = now
            else:
                gaps.append((now - last) * 1000)
            last = now
        if chunk.usage:
            usage = chunk.usage
    return start, first, time.perf_counter(), usage, gaps


async def run_level(client, model, prompts, concurrency, output_tokens):
    """Returns (stats, [(prompt index, request result)] for completed requests)."""
    gate = asyncio.Semaphore(concurrency)
    results = []

    async def worker(index, prompt):
        async with gate:
            try:
                results.append((index, await one_request(client, model, prompt, output_tokens)))
            except Exception as error:  # noqa: BLE001 - count failures, keep the run going
                results.append((index, error))

    began = time.perf_counter()
    await asyncio.gather(*(worker(i, p) for i, p in enumerate(prompts)))
    duration = time.perf_counter() - began

    indexed = [(i, r) for i, r in results if not isinstance(r, Exception) and r[1] is not None and r[3]]
    done = [r for _, r in indexed]
    ttft = [(first - start) * 1000 for start, first, *_ in done]
    tpot = [
        (end - first) * 1000 / (usage.completion_tokens - 1)
        for _, first, end, usage, _ in done
        if usage.completion_tokens > 1
    ]
    output = sum(usage.completion_tokens for _, _, _, usage, _ in done)
    prompt_tokens = [usage.prompt_tokens for _, _, _, usage, _ in done]
    stats = {
        "requests": len(prompts),
        "failed": len(prompts) - len(done),
        "prompt_tokens": round(sum(prompt_tokens) / len(prompt_tokens)) if prompt_tokens else None,
        "output_tokens": output,
        "duration_s": round(duration, 1),
        "requests_per_s": round(len(done) / duration, 3),
        "output_tokens_per_s": round(output / duration, 1),
        "ttft_p50_ms": round(percentile(ttft, 50)) if ttft else None,
        "ttft_p95_ms": round(percentile(ttft, 95)) if ttft else None,
        "tpot_p50_ms": round(percentile(tpot, 50), 1) if tpot else None,
    }
    return stats, indexed


async def run_rate(client, model, prompts, rate, output_tokens, warmup_s, seed):
    """Open loop: requests arrive as a Poisson process at `rate` per second, so an
    overloaded server shows up as a growing queue rather than a client that waits.
    Returns (stats, [(prompt index, request result)] for measured, completed requests)."""
    rng = random.Random(seed)
    offsets = list(itertools.accumulate(rng.expovariate(rate) for _ in prompts))
    began = time.perf_counter()
    results = []

    async def arrive(index, offset, prompt):
        await asyncio.sleep(max(0.0, began + offset - time.perf_counter()))
        try:
            _, first, end, usage, gaps = await one_request(client, model, prompt, output_tokens)
        except Exception as error:  # noqa: BLE001 - count failures, keep the run going
            results.append((index, offset, error))
        else:
            # Latency from the scheduled arrival, so a late client can't hide queueing.
            results.append((index, offset, (began + offset, first, end, usage, gaps)))

    await asyncio.gather(*(arrive(i, o, p) for i, (o, p) in enumerate(zip(offsets, prompts))))

    # Requests arriving during the warm-up fill an idle server; only later ones count.
    measured = [(i, r) for i, offset, r in results if offset >= warmup_s]
    indexed = [(i, r) for i, r in measured if not isinstance(r, Exception) and r[1] is not None and r[3]]
    done = [r for _, r in indexed]
    ttft = [(first - start) * 1000 for start, first, *_ in done]
    tpot = [
        (end - first) * 1000 / (usage.completion_tokens - 1)
        for _, first, end, usage, _ in done
        if usage.completion_tokens > 1
    ]
    output = sum(usage.completion_tokens for _, _, _, usage, _ in done)
    prompt_tokens = [usage.prompt_tokens for _, _, _, usage, _ in done]
    # Output tokens over the time they arrived in: the load the node took on. Close to
    # rate x 256 when the server keeps up; rows that miss the SLO overstate it.
    window = offsets[-1] - warmup_s
    stats = {
        "requests": len(prompts),
        "measured": len(measured),
        "failed": len(measured) - len(done),
        "prompt_tokens": round(sum(prompt_tokens) / len(prompt_tokens)) if prompt_tokens else None,
        "output_tokens": output,
        "duration_s": round(window, 1),
        "output_tokens_per_s": round(output / window, 1) if window > 0 else None,
        "ttft_p50_ms": round(percentile(ttft, 50)) if ttft else None,
        "ttft_p95_ms": round(percentile(ttft, 95)) if ttft else None,
        "tpot_p50_ms": round(percentile(tpot, 50), 1) if tpot else None,
        "tpot_p95_ms": round(percentile(tpot, 95), 1) if tpot else None,
    }
    return stats, indexed


def mixed_row(args, model, test, level, delivered, indexed) -> dict:
    """Mixed workload: TTFT for short and long prompts apart, and the gaps between streamed
    tokens, whose tail shows decode stalling while a long prompt is prefilled."""
    short = [(r[1] - r[0]) * 1000 for i, r in indexed if not is_long(args, i)]
    long_ = [(r[1] - r[0]) * 1000 for i, r in indexed if is_long(args, i)]
    gaps = [g for _, r in indexed for g in r[4]]
    return {
        "timestamp_utc": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
        "config": args.config,
        "model": model,
        "test": test,
        "level": level,
        "delivered_per_s": round(delivered, 3),
        "requests": len(indexed),
        "long_requests": len(long_),
        "ttft_p95_short_ms": round(percentile(short, 95)) if short else None,
        "ttft_p95_long_ms": round(percentile(long_, 95)) if long_ else None,
        "itl_p50_ms": round(percentile(gaps, 50), 1) if gaps else None,
        "itl_p99_ms": round(percentile(gaps, 99), 1) if gaps else None,
        "itl_max_ms": round(max(gaps), 1) if gaps else None,
    }


def print_mixed(row: dict) -> None:
    print(f"  short TTFT p95 {row['ttft_p95_short_ms']} ms, long TTFT p95 {row['ttft_p95_long_ms']} ms "
          f"({row['long_requests']} long), token gaps p50 {row['itl_p50_ms']} p99 {row['itl_p99_ms']} "
          f"max {row['itl_max_ms']} ms", flush=True)
    line = io.StringIO()
    csv.DictWriter(line, fieldnames=MIXED_COLUMNS, lineterminator="").writerow(row)
    print(f"MIXED,{line.getvalue()}", flush=True)


async def slo_test(client, model, args, instance_type, capacity, usd_per_hour) -> None:
    for rate in (float(r) for r in args.rates.split(",")):
        count = max(20, round(rate * args.duration_s))
        seed = args.seed + 10_000 + round(rate * 100)
        prompts = build_prompts(count, args, seed)
        print(f"rate {rate}/s: {count} requests", flush=True)
        stats, indexed = await run_rate(client, model, prompts, rate, args.output_tokens, args.warmup_s, seed)
        p95, tpot = stats["ttft_p95_ms"], stats["tpot_p50_ms"]
        meets = (
            stats["measured"] > 0 and stats["failed"] == 0
            and p95 is not None and p95 <= args.slo_ttft_ms
            and tpot is not None and tpot <= args.slo_tpot_ms
        )
        cost = (
            round(usd_per_hour / (stats["output_tokens_per_s"] * 3600) * 1_000_000, 3)
            if usd_per_hour and stats["output_tokens_per_s"]
            else None
        )
        row = {
            "timestamp_utc": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
            "config": args.config,
            "model": model,
            "instance_type": instance_type,
            "capacity_type": capacity,
            "usd_per_hour": usd_per_hour,
            "rate_per_s": rate,
            **stats,
            "meets_slo": meets,
            "usd_per_1m_output_tokens": cost,
        }
        # The random sample's own load in the measured window, which can sit 15% off the
        # nominal rate: the number to judge a configuration on (AGENTS.md).
        delivered = stats["measured"] / stats["duration_s"] if stats["duration_s"] else 0.0
        print(f"  delivered {delivered:.2f} requests/s, {stats['output_tokens_per_s']} tok/s, "
              f"TTFT p50 {stats['ttft_p50_ms']} ms p95 {p95} ms, TPOT p50 {tpot} ms, "
              f"${cost} per 1M output tokens, {stats['failed']} failed, "
              f"{'meets' if meets else 'misses'} the SLO", flush=True)
        line = io.StringIO()
        csv.DictWriter(line, fieldnames=SLO_COLUMNS, lineterminator="").writerow(row)
        print(f"SLO,{line.getvalue()}", flush=True)
        if args.workload == "mixed":
            print_mixed(mixed_row(args, model, "slo", rate, delivered, indexed))
        if p95 is None or p95 > args.stop_ttft_ms:
            print(f"stopping: TTFT p95 is past {args.stop_ttft_ms:.0f} ms", flush=True)
            break


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    # The SGLang stretch added sglang; both Services listen on port 8000.
    parser.add_argument("--engine", choices=["vllm", "sglang"], default="vllm",
                        help="engine under test: its Service, and the node priced")
    parser.add_argument("--base-url", help="default: http://<engine>.serving:8000/v1")
    parser.add_argument("--model", help="served model name; default: the one the engine serves")
    parser.add_argument("--config", default="baseline", help="label for this run, e.g. baseline-bf16")
    # 32 joined in weekend 4: BF16's KV-cache wall (~29 requests) sits between 16 and 64.
    # Each level's prompts are seeded by seed + level, so the other levels didn't change.
    parser.add_argument("--concurrency", default="1,4,16,32,64")
    # 390 words measured 394 prompt tokens with Qwen3's tokenizer. Keep it fixed: the
    # baseline in bench/results.csv used it.
    parser.add_argument("--prompt-words", type=int, default=390, help="about 400 prompt tokens")
    parser.add_argument("--workload", choices=["random", "shared-prefix", "mixed"], default="random",
                        help="random: no shared prefixes (every baseline run); shared-prefix: "
                             "the same --prefix-words block before every prompt; mixed: every "
                             "10th prompt --long-words long")
    parser.add_argument("--prefix-words", type=int, default=1000, help="shared-prefix: about 1,000 tokens")
    parser.add_argument("--long-words", type=int, default=6000, help="mixed: about 6,000 tokens")
    parser.add_argument("--output-tokens", type=int, default=256)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--prometheus", default="http://kps-prometheus.monitoring:9090")
    # SLO test (open loop). Added in weekend 4; the concurrency sweep above is unchanged.
    parser.add_argument("--rates", help="run the SLO test at these arrival rates (requests/s), e.g. 0.5,1,1.5")
    parser.add_argument("--duration-s", type=float, default=120, help="SLO test: arrivals per rate")
    parser.add_argument("--warmup-s", type=float, default=30, help="SLO test: arrivals left out of the stats")
    parser.add_argument("--slo-ttft-ms", type=float, default=2000, help="SLO: TTFT p95 limit (AGENTS.md)")
    parser.add_argument("--slo-tpot-ms", type=float, default=100, help="SLO: TPOT p50 limit (AGENTS.md)")
    parser.add_argument("--stop-ttft-ms", type=float, default=10000, help="SLO test: stop once TTFT p95 passes this")
    args = parser.parse_args()

    api_key = os.environ.get("VLLM_API_KEY")
    if not api_key:
        print("VLLM_API_KEY is not set.", file=sys.stderr)
        return 1
    base_url = args.base_url or f"http://{args.engine}.serving:8000/v1"
    client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=600)
    # Each model variant has its own served name (qwen3-8b, qwen3-8b-fp8, ...), so the
    # model column records what actually ran.
    model = args.model or (await client.models.list()).data[0].id
    instance_type, capacity, usd_per_hour = gpu_node_price(args.prometheus, args.engine)
    print(f"target {base_url}, model {model}, node {instance_type} ({capacity}), "
          f"${usd_per_hour}/h, workload {args.workload}", flush=True)

    print("warming up", flush=True)
    await run_level(client, model, build_prompts(2, args, seed=0), 2, 16)

    if args.rates:
        await slo_test(client, model, args, instance_type, capacity, usd_per_hour)
        return 0

    for concurrency in (int(c) for c in args.concurrency.split(",")):
        count = max(10, 2 * concurrency)
        prompts = build_prompts(count, args, args.seed + concurrency)
        print(f"concurrency {concurrency}: {count} requests", flush=True)
        stats, indexed = await run_level(client, model, prompts, concurrency, args.output_tokens)
        cost = (
            round(usd_per_hour / (stats["output_tokens_per_s"] * 3600) * 1_000_000, 3)
            if usd_per_hour and stats["output_tokens_per_s"]
            else None
        )
        row = {
            "timestamp_utc": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
            "config": args.config,
            "model": model,
            "instance_type": instance_type,
            "capacity_type": capacity,
            "usd_per_hour": usd_per_hour,
            "concurrency": concurrency,
            **stats,
            "usd_per_1m_output_tokens": cost,
        }
        print(f"  {stats['output_tokens_per_s']} tok/s, TTFT p50 {stats['ttft_p50_ms']} ms "
              f"p95 {stats['ttft_p95_ms']} ms, TPOT p50 {stats['tpot_p50_ms']} ms, "
              f"${cost} per 1M output tokens, {stats['failed']} failed", flush=True)
        line = io.StringIO()
        csv.DictWriter(line, fieldnames=COLUMNS, lineterminator="").writerow(row)
        print(f"RESULT,{line.getvalue()}", flush=True)
        if args.workload == "mixed":
            print_mixed(mixed_row(args, model, "sweep", concurrency, stats["requests_per_s"], indexed))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
