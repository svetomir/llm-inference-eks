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

--workload multi-prefix (the llm-d router stretch) puts one of --prefixes distinct
~1,000-token blocks in front of each prompt, picked at random from the sample's seed, like
a service with many system prompts. Block i comes from seed PREFIX_SEED + i, so block 0 is
the shared-prefix block and --prefixes 1 sends exactly the shared-prefix prompts. Label
runs <config>@multi-prefix for the default 8 blocks, <config>@multi-prefix-<N> otherwise.
To send the requests through the llm-d router instead of the Service, pass its --base-url.

The price is that of every node the engine's pods run on, summed, read once at the start:
two replicas on two g6.xlarge nodes record "2x g6.xlarge" and both nodes' price. Before
the router stretch it priced only the first pod's node.

--prompt-set N (the router stretch) draws other words for the same prompt lengths, arrival
times and multi-prefix blocks. vLLM's prefix cache keeps a run's prompts, so a second run
of the same sample on the same pods found most of them cached; give each run on the same
pods its own set. Set 0, the default, sends exactly the prompts of every earlier run.

--routing-stats (the router stretch) reads per-replica counters from Prometheus before the
first level and after each one, waiting --scrape-wait-s for a scrape: requests finished,
and prompt tokens looked up in and served from vLLM's prefix cache. It prints one ROUTING
line per level, in bench/routing.csv's column order. The counts cover every request of the
level, the SLO test's warm-up arrivals included.
"""

import argparse
import asyncio
import collections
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
# --routing-stats only (bench/routing.csv): one row per sweep level or SLO-test rate.
# The *_by_replica columns list the replicas in pod-name order, separated by "|".
ROUTING_COLUMNS = [
    "timestamp_utc", "config", "model", "test", "level", "delivered_per_s", "replicas",
    "requests_by_replica", "busiest_share", "prompt_tokens_queried", "prompt_tokens_hit",
    "prefix_hit_rate", "hit_rate_by_replica",
]
# A Deployment's pods are named <deployment>-<replicaset hash>-<pod hash>. Matching that
# shape keeps other pods whose names start with the engine's out of the price and the
# routing counters.
ENGINE_POD = "{engine}-[a-z0-9]+-[a-z0-9]+"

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
# independent of the per-request text. The multi-prefix workload's block i uses
# PREFIX_SEED + i, so its block 0 is this one.
PREFIX_SEED = 1234


def make_shared_prefix(words: int, index: int = 0) -> str:
    rng = random.Random(PREFIX_SEED + index)
    return "Reference notes: " + " ".join(rng.choice(WORDS) for _ in range(words)) + "\n\n"


LONG_EVERY = 10  # mixed workload: every 10th prompt is long


def is_long(args, index: int) -> bool:
    return args.workload == "mixed" and index % LONG_EVERY == LONG_EVERY - 1


# --prompt-set N shifts the seed of the prompts' words by this much per set, past every
# other seed used here, so each set's prompts are new to vLLM's prefix cache.
PROMPT_SET_STRIDE = 1_000_000


def build_prompts(count: int, args, seed: int) -> list[str]:
    """The workload's prompts; for the default workload and prompt set 0, exactly
    make_prompts'. The prompt set changes the words, never the arrival times (run_rate
    seeds those) or which block a multi-prefix request gets."""
    words_seed = seed + PROMPT_SET_STRIDE * args.prompt_set
    prompts = make_prompts(count, args.prompt_words, seed=words_seed)
    if args.workload == "shared-prefix":
        prefix = make_shared_prefix(args.prefix_words)
        prompts = [prefix + p for p in prompts]
    elif args.workload == "multi-prefix":
        # Each request's block from the sample's own seed: every run of a sample sends the
        # same blocks in the same places, whichever path it goes through.
        prefixes = [make_shared_prefix(args.prefix_words, i) for i in range(args.prefixes)]
        rng = random.Random(seed + 70_000)
        prompts = [prefixes[rng.randrange(args.prefixes)] + p for p in prompts]
    elif args.workload == "mixed":
        # Long prompts from their own seed, swapped in at fixed positions, so every run
        # sends the same ones in the same places.
        long_prompts = make_prompts(count // LONG_EVERY + 1, args.long_words, seed=words_seed + 50_000)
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
    """(instance type, capacity type, $/hour) of the nodes the engine's pods run on, from
    OpenCost. Several nodes are summed: two g6.xlarge are "2x g6.xlarge" at both prices."""
    try:
        # Only pods on a node: a replica KEDA added that's still Pending has node="".
        pod = ENGINE_POD.format(engine=engine)
        pods = prometheus(url, f'kube_pod_info{{namespace="serving", pod=~"{pod}", node!=""}}')
        nodes = sorted({p["metric"]["node"] for p in pods})
        if not nodes:
            raise LookupError(f"no {engine} pod on a node")
        types, capacities, usd_per_hour = [], set(), 0.0
        for node in nodes:
            cost = prometheus(url, f'node_total_hourly_cost{{node="{node}"}}')[0]
            spot = prometheus(url, f'kubecost_node_is_spot{{node="{node}"}}')
            capacities.add("spot" if spot and float(spot[0]["value"][1]) == 1 else "on-demand")
            types.append(cost["metric"].get("instance_type", "unknown"))
            usd_per_hour += float(cost["value"][1])
        counts = collections.Counter(types)
        instance_type = "+".join(f"{n}x {t}" if n > 1 else t for t, n in sorted(counts.items()))
        return instance_type, "+".join(sorted(capacities)), usd_per_hour
    except Exception as error:  # noqa: BLE001 - cost is optional; latency results still count
        print(f"warning: no node price from Prometheus ({error}); cost left blank", file=sys.stderr)
        return "unknown", "unknown", None


# --routing-stats: vLLM's counters, per pod.
COUNTERS = {
    "requests": "vllm:request_success_total",
    "queried": "vllm:prefix_cache_queries_total",
    "hit": "vllm:prefix_cache_hits_total",
}


def read_counters(url: str) -> dict[str, dict[str, float]]:
    """{pod: {counter: total}} for the vLLM pods, as Prometheus last scraped them."""
    totals: dict[str, dict[str, float]] = {}
    pod = ENGINE_POD.format(engine="vllm")
    for key, metric in COUNTERS.items():
        for series in prometheus(url, f'sum by (pod) ({metric}{{namespace="serving", pod=~"{pod}"}})'):
            totals.setdefault(series["metric"]["pod"], {})[key] = float(series["value"][1])
    return totals


async def snapshot(args) -> dict[str, dict[str, float]] | None:
    """Counters once Prometheus has scraped the requests just finished (every 15 s), or
    None if it can't be read: the level's ROUTING line is then skipped, not the test."""
    await asyncio.sleep(args.scrape_wait_s)
    try:
        return read_counters(args.prometheus)
    except Exception as error:  # noqa: BLE001 - routing stats are optional
        print(f"warning: no routing counters from Prometheus ({error})", file=sys.stderr)
        return None


def routing_row(args, model, test, level, delivered, before, after) -> dict:
    """What each replica served between two snapshots, and how much of the prompts its
    prefix cache held. A pod whose counters went down restarted: its numbers are unknown."""
    per_pod = {}
    for pod in sorted(after):
        delta = {k: after[pod].get(k, 0.0) - before.get(pod, {}).get(k, 0.0) for k in COUNTERS}
        per_pod[pod] = delta if min(delta.values()) >= 0 else None
        if per_pod[pod] is None:
            print(f"warning: {pod}'s counters went down (restart?); left out", file=sys.stderr)
    known = [d for d in per_pod.values() if d is not None]
    requests = sum(d["requests"] for d in known)
    queried = sum(d["queried"] for d in known)
    hit = sum(d["hit"] for d in known)
    return {
        "timestamp_utc": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
        "config": args.config,
        "model": model,
        "test": test,
        "level": level,
        "delivered_per_s": round(delivered, 3),
        "replicas": len(per_pod),
        "requests_by_replica": "|".join("?" if d is None else str(round(d["requests"])) for d in per_pod.values()),
        "busiest_share": (
            round(max(d["requests"] for d in known) / requests, 3)
            if requests and len(known) == len(per_pod) else None
        ),
        "prompt_tokens_queried": round(queried),
        "prompt_tokens_hit": round(hit),
        "prefix_hit_rate": round(hit / queried, 3) if queried else None,
        "hit_rate_by_replica": "|".join(
            f"{d['hit'] / d['queried']:.3f}" if d and d["queried"] else "" for d in per_pod.values()
        ),
    }


def print_routing(row: dict) -> None:
    print(f"  {row['replicas']} replicas: requests {row['requests_by_replica']} (busiest "
          f"{row['busiest_share']}), prefix cache hit {row['prefix_hit_rate']} "
          f"({row['hit_rate_by_replica']})", flush=True)
    line = io.StringIO()
    csv.DictWriter(line, fieldnames=ROUTING_COLUMNS, lineterminator="").writerow(row)
    print(f"ROUTING,{line.getvalue()}", flush=True)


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


async def slo_test(client, model, args, instance_type, capacity, usd_per_hour, counters) -> None:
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
        if args.routing_stats:
            after = await snapshot(args)
            if counters is not None and after is not None:
                print_routing(routing_row(args, model, "slo", rate, delivered, counters, after))
            counters = after
        if p95 is None or p95 > args.stop_ttft_ms:
            print(f"stopping: TTFT p95 is past {args.stop_ttft_ms:.0f} ms", flush=True)
            break


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    # The SGLang stretch added sglang; both Services listen on port 8000.
    parser.add_argument("--engine", choices=["vllm", "sglang"], default="vllm",
                        help="engine under test: its Service, and the node priced")
    parser.add_argument("--base-url", help="default: http://<engine>.serving:8000/v1; the llm-d "
                                           "router: http://llm-d-router-epp.serving:8081/v1")
    parser.add_argument("--model", help="served model name; default: the one the engine serves")
    parser.add_argument("--config", default="baseline", help="label for this run, e.g. baseline-bf16")
    # 32 joined in weekend 4: BF16's KV-cache wall (~29 requests) sits between 16 and 64.
    # Each level's prompts are seeded by seed + level, so the other levels didn't change.
    parser.add_argument("--concurrency", default="1,4,16,32,64")
    # 390 words measured 394 prompt tokens with Qwen3's tokenizer. Keep it fixed: the
    # baseline in bench/results.csv used it.
    parser.add_argument("--prompt-words", type=int, default=390, help="about 400 prompt tokens")
    parser.add_argument("--workload", choices=["random", "shared-prefix", "mixed", "multi-prefix"],
                        default="random",
                        help="random: no shared prefixes (every baseline run); shared-prefix: "
                             "the same --prefix-words block before every prompt; mixed: every "
                             "10th prompt --long-words long; multi-prefix: one of --prefixes "
                             "blocks before each prompt")
    parser.add_argument("--prefix-words", type=int, default=1000,
                        help="shared-prefix and multi-prefix: about 1,000 tokens")
    parser.add_argument("--prefixes", type=int, default=8, help="multi-prefix: how many distinct blocks")
    parser.add_argument("--long-words", type=int, default=6000, help="mixed: about 6,000 tokens")
    parser.add_argument("--output-tokens", type=int, default=256)
    parser.add_argument("--seed", type=int, default=42)
    # Router stretch: vLLM's prefix cache keeps a run's prompts, so a second run of the same
    # sample on the same pods finds them cached. 0 is every earlier run's prompts.
    parser.add_argument("--prompt-set", type=int, default=0,
                        help="other words, same lengths and arrivals: one per run on the same pods")
    parser.add_argument("--prometheus", default="http://kps-prometheus.monitoring:9090")
    # SLO test (open loop). Added in weekend 4; the concurrency sweep above is unchanged.
    parser.add_argument("--rates", help="run the SLO test at these arrival rates (requests/s), e.g. 0.5,1,1.5")
    parser.add_argument("--duration-s", type=float, default=120, help="SLO test: arrivals per rate")
    parser.add_argument("--warmup-s", type=float, default=30, help="SLO test: arrivals left out of the stats")
    parser.add_argument("--slo-ttft-ms", type=float, default=2000, help="SLO: TTFT p95 limit (AGENTS.md)")
    parser.add_argument("--slo-tpot-ms", type=float, default=100, help="SLO: TPOT p50 limit (AGENTS.md)")
    parser.add_argument("--stop-ttft-ms", type=float, default=10000, help="SLO test: stop once TTFT p95 passes this")
    # Router stretch. Off by default: it adds --scrape-wait-s after every level.
    parser.add_argument("--routing-stats", action="store_true",
                        help="per level: requests and prefix-cache hits on each vLLM replica")
    parser.add_argument("--scrape-wait-s", type=float, default=30,
                        help="routing stats: wait this long for Prometheus (scrapes vLLM every 15 s)")
    args = parser.parse_args()
    if args.routing_stats and args.engine != "vllm":
        parser.error("--routing-stats reads vLLM's counters; SGLang's have other names")
    if args.prefixes < 1:
        parser.error("--prefixes must be at least 1")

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
    workload = f"{args.workload} ({args.prefixes} blocks)" if args.workload == "multi-prefix" else args.workload
    print(f"target {base_url}, model {model}, nodes {instance_type} ({capacity}), "
          f"${usd_per_hour}/h, workload {workload}, prompt set {args.prompt_set}", flush=True)

    print("warming up", flush=True)
    await run_level(client, model, build_prompts(2, args, seed=0), 2, 16)
    # After the warm-up, so its requests aren't counted in the first level.
    counters = await snapshot(args) if args.routing_stats else None

    if args.rates:
        await slo_test(client, model, args, instance_type, capacity, usd_per_hour, counters)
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
        if args.routing_stats:
            after = await snapshot(args)
            if counters is not None and after is not None:
                print_routing(routing_row(args, model, "sweep", concurrency, stats["requests_per_s"], counters, after))
            counters = after
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
