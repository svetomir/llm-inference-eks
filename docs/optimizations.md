# Optimizations

Weekend 4: each run changes one setting from the BF16 baseline (`docs/baseline.md`) or from the best configuration so far. Every run uses the same g6.xlarge (one NVIDIA L4, on-demand, $0.8048 an hour) and vLLM v0.34.0.

Each configuration gets three measurements:

- **Concurrency sweep** (`bench/results.csv`): N requests in flight at 1, 4, 16, 32 and 64.
- **SLO test** (`bench/slo.csv`): requests arrive at random (Poisson) at rising rates.
- **Quality check** (`bench/quality.csv`): GSM8K, whenever the math changes.

The SLO is TTFT p95 ≤ 2 s and time per output token p50 ≤ 100 ms. The test runs one random sample per nominal rate, 0.5 to 3.75 requests/s, and every configuration gets the same samples (fixed seeds). A sample's load in its measured window can land 15% off its nominal rate: the "2.75" sample delivers 2.44 requests/s, and the "3.0" sample 3.45, more than the "3.25" and "3.5" samples. So a configuration is judged on delivered load (`measured / duration_s` in `bench/slo.csv`): its result is the highest delivered load it served within the SLO, priced by that row's cost column. The lowest delivered load it failed brackets the result from above.

## Results so far

**Best: AWQ 4-bit weights with an FP8 KV cache, $0.25 per 1M output tokens within the SLO, 3.7× cheaper than BF16's $0.94, with no measurable loss on GSM8K.** It served 3.45 requests/s delivered against BF16's 0.93. Each result is bracketed by the lowest load it missed, which puts the gain between 2.7× and 4.0×. On spot capacity, priced but not run, it would cost $0.16 to $0.23 depending on the zone, in an instance type AWS reclaims often (see the last section).

| Configuration | Change | Highest load within the SLO | Lowest load that missed | $ per 1M output tokens | GSM8K |
| --- | --- | --- | --- | --- | --- |
| `awq-kv-fp8` | AWQ plus an FP8 KV cache | 3.45 requests/s | 3.69 | **0.25** | 94.8% |
| `awq` | AWQ 4-bit weights, vLLM's default Marlin kernel (FP16 math) | 2.44 requests/s | 3.45 | 0.36 | 94.8% |
| `fp8-triton` | FP8 weights, Triton kernel (FP8 math) | 2.38 requests/s | 3.45 | 0.37 | 94.4% |
| `fp8` | FP8 weights, vLLM's default Marlin kernel (BF16 math) | 1.99 requests/s | 2.34 | 0.44 | 92.0% (2 runs) |
| `baseline-bf16` | none | 0.93 requests/s | 1.29 | 0.94 | 93.8% (2 runs) |

No sample delivers between 2.44 and 3.34 requests/s, so `awq` and `fp8-triton` can't be told apart on capacity; at the same load, AWQ's time per output token is lower. BF16 and the quantized configurations fail differently. BF16 runs out of KV cache: at 1.29 requests/s about 30 requests are in flight, past the 29 its cache holds, so requests queue and TTFT p95 jumps to 8 s while time per output token is still 89 ms. The quantized configurations never queue for cache; they fail when each decode step gets too slow.

## Why the SLO uses random arrivals

The sweep starts N requests at once, so its TTFT p95 is the time to prefill a burst of N prompts. For BF16 that is 16 × 394 tokens at about 3,100 tokens/s: 2.0 s. That penalizes anything that slows prefill, even when it serves steady traffic better. Real traffic arrives spread out, which is what the SLO test sends; vLLM's `bench serve` and MLPerf's server scenario do the same. The sweep stays as it was, so runs remain comparable with the baseline.

## FP8 weights (`fp8`)

Qwen's [Qwen3-8B-FP8](https://huggingface.co/Qwen/Qwen3-8B-FP8): FP8 weights in 128×128 blocks, an 8.8 GiB checkpoint against 15.3 GiB. The embedding and output layers (2.3 GiB) stay in BF16. vLLM fit an 8.86 GiB KV cache, 64,512 tokens, against 2.6 GiB and 18,944 tokens for BF16: room for about 99 requests of 650 tokens instead of 29.

**On the L4, vLLM computes these FP8 layers in BF16.** It chose `MarlinFP8ScaledMMLinearKernel` and warned of "weight-only FP8": weights are stored in FP8 and widened to BF16 inside the kernel. The L4 (Ada, SM89) has FP8 tensor cores, but vLLM's block-scaled FP8 kernels need Hopper's TMA, and no Ada kernel has been merged yet ([vLLM issue #58241](https://github.com/vllm-project/vllm/issues/58241)).

| Concurrency | Output tokens/s, BF16 → FP8 | TTFT p95 | Time per output token p50 | $ per 1M output tokens |
| --- | --- | --- | --- | --- |
| 1 | 16.5 → 29.0 | 176 → 187 ms | 60.2 → 33.9 ms | 13.55 → 7.71 |
| 4 | 50.7 → 90.1 | 570 → 670 ms | 64.2 → 35.1 ms | 4.41 → 2.48 |
| 16 | 208.7 → 323.3 | 2.04 → 2.56 s | 71.3 → 42.7 ms | 1.07 → 0.69 |
| 32 | 276.8 → 484.3 | 3.97 → 5.19 s | 88.8 → 56.1 ms | 0.81 → 0.46 |
| 64 | 320.6 → 628.8 | 29.8 → 10.4 s | 94.8 → 90.8 ms | 0.70 → 0.36 |

- **Decoding is 1.8× faster.** Each token reads about 8.2 GB of weights instead of 15.1 GB.
- **Prefill is about 20% slower,** about 2,460 prompt tokens/s against 3,100. Marlin pays for widening the weights at prefill's large batch sizes. The burst arithmetic still holds: 16 × 394 / 2,460 = 2.56 s, and 64 × 394 / 2,460 = 10.2 s against 10.4 s measured.
- **Concurrency 64 no longer queues for KV cache,** so its cost halves, to $0.36.
- **SLO test: within the SLO up to 1.99 requests/s delivered, $0.44 per 1M output tokens.** At 2.34 to 2.38 delivered it misses on time per output token, about 145 ms, while TTFT p95 is still 1.0 s. Near capacity more requests run at once, and Marlin's BF16 math makes each step slower.
- **Quality: 91.6% and 92.4% on GSM8K in two runs,** against BF16's 94.4% and 93.2%. Only 4 problems are right in both BF16 runs and wrong in both Marlin runs, and 1 goes the other way (p = 0.38): no measurable loss.

## FP8 math with Triton (`fp8-triton`)

The same checkpoint with `--linear-backend=triton`. vLLM selected `TritonFp8BlockScaledMMKernel`, which quantizes activations to FP8 too and runs on the L4's FP8 tensor cores. The KV cache grew slightly, to 65,536 tokens, probably because Marlin's repacked weight copy is gone.

| Concurrency | Output tokens/s, Marlin → Triton | TTFT p95 | Time per output token p50 | $ per 1M output tokens |
| --- | --- | --- | --- | --- |
| 1 | 29.0 → 24.6 | 187 → 118 ms | 33.9 → 40.3 ms | 7.71 → 9.09 |
| 4 | 90.1 → 80.0 | 670 → 414 ms | 35.1 → 40.6 ms | 2.48 → 2.79 |
| 16 | 323.3 → 314.2 | 2.56 → 1.49 s | 42.7 → 47.0 ms | 0.69 → 0.71 |
| 32 | 484.3 → 512.1 | 5.19 → 3.06 s | 56.1 → 56.5 ms | 0.46 → 0.44 |
| 64 | 628.8 → 748.8 | 10.4 → 6.07 s | 90.8 → 78.7 ms | 0.36 → 0.30 |

- **Prefill runs at about 4,150 prompt tokens/s:** 1.34× BF16 and 1.69× Marlin. The burst arithmetic holds at 16, 32 and 64. It falls short of the tensor cores' 2× over BF16, probably because vLLM has no tuned Triton configs for the L4, and attention and the output layer stay in BF16.
- **Decoding is 19% slower than Marlin at concurrency 1** (40.3 against 33.9 ms), not the 3× that per-kernel timings on an L4 suggested: the matrix multiplies are only part of each step. At 32 they match, and at 64 Triton is faster, as compute takes a larger share of each step.
- **Weight-only FP8 suits memory-bound work, FP8 math suits compute-bound work.** Marlin wins at low concurrency, where decoding waits on memory. Triton wins on prefill and large batches.
- **Quality: 94.4% on GSM8K,** the same as BF16's first run: 3 problems lost and 3 gained against it (p = 1.00). Quantizing activations to FP8 cost nothing measurable. Against Marlin's first run it looked better (1 lost, 8 gained, p = 0.04), but Marlin's second run erased that: single runs flip 5 or 6 problems by chance.
- **SLO test: within the SLO up to 2.38 requests/s delivered, $0.37 per 1M output tokens,** against Marlin's 1.99. Up to there, TTFT p95 stays between 263 and 484 ms (Marlin: 384 to 730 ms), while time per output token rises from 43 to 74 ms. At 2.34 to 2.38 delivered, where Marlin's time per token jumps to 145 ms, Triton holds 71 to 74 ms. At 3.45 delivered, past the 2.9 per second the sweep peaked at, the queue grows: TTFT p95 8.7 s and 141 ms per token. With spread-out arrivals TTFT stays far under 2 s until the server runs out of throughput, so the SLO comes down to capacity.

## AWQ 4-bit weights (`awq`)

Qwen's [Qwen3-8B-AWQ](https://huggingface.co/Qwen/Qwen3-8B-AWQ): 4-bit weights in groups of 128, a 5.7 GiB checkpoint, with FP16 activations (the checkpoint's dtype). vLLM chose `MarlinLinearKernel`: 4-bit weights, 16-bit math. It fit an 88,064-token KV cache, room for about 135 requests of 650 tokens, and the pod went from restart to ready in about 2 minutes.

| Concurrency | Output tokens/s, FP8 Triton → AWQ | TTFT p95 | Time per output token p50 | $ per 1M output tokens |
| --- | --- | --- | --- | --- |
| 1 | 24.6 → 46.2 | 118 → 132 ms | 40.3 → 21.2 ms | 9.09 → 4.84 |
| 4 | 80.0 → 140.9 | 414 → 492 ms | 40.6 → 22.3 ms | 2.79 → 1.59 |
| 16 | 314.2 → 464.5 | 1.49 → 1.94 s | 47.0 → 29.3 ms | 0.71 → 0.48 |
| 32 | 512.1 → 654.9 | 3.06 → 3.96 s | 56.5 → 41.3 ms | 0.44 → 0.34 |
| 64 | 748.8 → 794.5 | 6.07 → 7.99 s | 78.7 → 72.1 ms | 0.30 → 0.28 |

- **Decoding is 1.9× faster than FP8 Triton at concurrency 1,** 46.2 tokens/s: each token reads about 4.9 GB.
- **Prefill runs at about 3,200 prompt tokens/s,** a little faster than BF16 and behind Triton's 4,150, so burst TTFT falls between the two.
- **The highest throughput of any configuration:** 3.10 requests/s at concurrency 64.
- **SLO test: within the SLO up to 2.44 requests/s delivered, $0.36 per 1M output tokens.** There, TTFT p95 is 500 ms and time per output token 48.5 ms; at 3.45 delivered both collapse (10.3 s and 194 ms). At the same loads where FP8 Triton spent 71 to 74 ms per token, AWQ spends 49.
- **The KV cache isn't what limits it.** At 2.44 requests/s about 31 requests are in flight (2.44 per second × about 12.6 s each), filling under a fifth of the KV cache. Capacity is set by how long each decode step takes, so a larger KV cache (`--kv-cache-memory`) wouldn't raise it.
- **Quality: 94.8% on GSM8K,** 6 problems lost and 10 gained against BF16 (p = 0.45): no measurable loss on this benchmark. Losses from 4-bit weights tend to show first on harder or long-context tasks, which this check doesn't cover.
- Rates 1.5 and up come from a second run. A quality check overlapped the first run at 1.5 and 1.75 requests/s, and that run's log was lost before the higher rates were saved. Each rate replays the same arrivals from its seed.

## AWQ with an FP8 KV cache (`awq-kv-fp8`)

AWQ plus `--kv-cache-dtype=fp8`: the KV cache is stored in FP8 (e4m3) without calibrated scales, which halves the bytes attention reads each decode step. vLLM switched attention to FlashInfer (FP16 queries, FP8 cache) and fit 165,888 tokens, 1.9× AWQ's 88,064. The backend switch means this run may change two things; the gain's pattern below fits the cache, not the backend.

| Concurrency | Output tokens/s, AWQ → + FP8 KV | Time per output token p50 | $ per 1M output tokens |
| --- | --- | --- | --- |
| 1 | 46.2 → 46.4 | 21.2 → 21.1 ms | 4.84 → 4.82 |
| 4 | 140.9 → 144.1 | 22.3 → 21.8 ms | 1.59 → 1.55 |
| 16 | 464.5 → 503.3 | 29.3 → 26.7 ms | 0.48 → 0.44 |
| 32 | 654.9 → 732.9 | 41.3 → 36.3 ms | 0.34 → 0.31 |
| 64 | 794.5 → 908.4 | 72.1 → 62.2 ms | 0.28 → 0.25 |

- **The gain grows with concurrency:** none at 1, 8% at 16, 14% at 64. One request reads little KV cache; at the knee, about 30 requests of about 520 tokens read about 2.6 GB of it per step, beside 4.9 GB of weights.
- **Prefill is unchanged:** TTFT p95 at concurrency 16 went from 1.94 to 1.90 s.
- **SLO test: within the SLO up to 3.45 requests/s delivered, $0.25 per 1M output tokens,** against AWQ's 2.44. It misses at 3.69 delivered, on time per output token (144 ms; TTFT p95 is still 949 ms), so its limit lies between 3.45 and 3.69: $0.24 to $0.25. This run tested from the "2.5" sample up; AWQ passed everything below that with room to spare.
- **Quality: 94.8% on GSM8K,** the same as AWQ: 6 problems lost and 10 gained against BF16 (p = 0.45). Three answers hit the 1,024-token limit, against none for AWQ, but none of them loops: they are long re-checks of three problems AWQ also got wrong, at 459 to 944 tokens. Median answer length is unchanged (297 tokens against 303).

## Spot vs on-demand (`awq-kv-fp8`, priced, not run)

AWS declined this account's spot quota for G instances, so spot is priced rather than run: the best configuration's measured throughput at the highest load it served within the SLO (884 output tokens/s at 3.45 requests/s), at g6.xlarge spot prices in the cluster's three zones (`aws ec2 describe-spot-price-history`, 2026-11-06 to 2026-12-06).

| Zone (ID) | 30-day time-weighted mean | Below on-demand | Price on 2026-12-06 | $ per 1M output tokens at the mean |
| --- | --- | --- | --- | --- |
| us-east-1d (use1-az4) | $0.509/h | 37% | $0.737/h | 0.16 |
| us-east-1b (use1-az1) | $0.558/h | 31% | $0.657/h | 0.18 |
| us-east-1c (use1-az2) | $0.730/h | 9% | $0.744/h | 0.23 |
| on-demand | $0.805/h | | | 0.25 |

- **Spot would have cut $0.25 to $0.16 to $0.23 per 1M output tokens over the past month, depending on the zone; at the latest prices, $0.21 to $0.23.** AWS's Spot Instance Advisor lists a 49% saving for g6.xlarge in us-east-1; the price history of the cluster's zones shows 9 to 37%.
- **g6.xlarge is in the Advisor's worst interruption band:** more than 20% of instances reclaimed in the past month (g6.2xlarge: 10 to 15%, for a 46% saving).
- **Each interruption costs what the failure test measured** (`docs/failure-test.md`): about 6.5 minutes without service on one replica, a few in-flight requests on two. Spot's 2-minute warning is shorter than the cold start, so it can't hide the gap for a single replica.
- **So spot only makes sense here with a second replica,** and the usual middle ground is one on-demand replica plus spot for the rest. On two replicas, swapping the second one to spot saves 5 to 18% ($1.31 to $1.53 an hour against $1.61), at these prices.

## Prefix caching (`@shared-prefix` workload)

vLLM caches prompt prefixes by default, but the normal workload never shares one, so caching can't help there. This workload puts the same ~1,000-token block before every prompt, like a long system prompt: 1,398 tokens in all. The best configuration ran it with caching on (vLLM's default) and off (`--disable-prefix-caching`). vLLM caches in 64-token blocks, so 960 of each prompt's 1,398 tokens can be reused, a 69% hit rate; vLLM reported 68.7%.

| Shared-prefix workload | Caching off | Caching on |
| --- | --- | --- |
| SLO: highest load within (lowest missed) | 0.93 requests/s (1.29) | 2.44 requests/s (3.34) |
| $ per 1M output tokens | 0.94 | 0.36 |
| TTFT p95 at concurrency 1 | 430 ms | 142 ms |
| TTFT p95 at concurrency 16 | 6.63 s | 2.15 s |
| Output tokens/s at concurrency 64 | 374 | 786 |

- **Caching makes the shared block nearly free to prefill.** At concurrency 1, TTFT falls from 430 to 142 ms, close to the normal workload's 130 ms for a 394-token prompt. Without it, every request prefills all 1,398 tokens at about 3,300 tokens/s.
- **It fits 2.6× the load within the SLO, at 62% lower cost.** Without caching the server first misses on TTFT (p95 2.06 s at 1.29 requests/s), because prefill saturates the GPU. With it, it misses on time per output token (117 ms at 3.34).
- **A cached prefix still costs decode time.** Each step reads every request's whole KV cache, so against the normal workload, time per output token at concurrency 64 rises from 62 to 73 ms, and the SLO limit falls from 3.45 to 2.44 requests/s.
- **The win depends on traffic sharing prefixes:** one system prompt across a service, few-shot templates, multi-turn chats where each turn repeats the ones before. With two replicas, it also depends on requests reaching the replica that already holds their prefix, which is what a prefix-aware router is for: with 128 prefixes, too many for one replica's cache, the llm-d router fit 30% more load than a plain Service (`docs/router.md`).

## Chunked prefill (`@mixed` workload)

vLLM splits a long prompt's prefill into chunks of at most `--max-num-batched-tokens` per step, and keeps decoding the other requests in the same steps. The normal workload's 394-token prompts never reach the limit, so this workload makes every 10th prompt ~6,000 tokens (966 on average). The best configuration ran it at three limits: 512, vLLM's default, and 8,192. vLLM doesn't log the default; the stalls below put it at 2,048. Each ran the SLO test at the samples that deliver 0.93, 1.29 and 1.70 requests/s, and `bench/mixed.csv` splits TTFT into short and long prompts and records the gaps between streamed tokens.

| At 1.70 requests/s delivered | 512 | Default (2,048) | 8,192 |
| --- | --- | --- | --- |
| Longest gap between tokens | 0.20 s | 0.73 s | 2.26 s |
| Gap between tokens, p99 | 0.20 s | 0.72 s | 2.03 s |
| TTFT p95, long prompts | 2.66 s | 2.52 s | 2.38 s |
| TTFT p95, short prompts | 2.45 s | 2.50 s | 2.36 s |
| Time per output token p50 | 64.4 ms | 72.3 ms | 72.2 ms |

- **The limit sets how long streams stall.** A step that carries a prompt chunk takes as long as the chunk's prefill, about 0.2, 0.7 and 2 s at roughly 3,300 prompt tokens/s, and every request decoding at that moment waits for it. The smallest limit also lowers median time per output token near capacity, from 72 to 64 ms.
- **Long prompts' TTFT moves only about 5% either way.** The prefill work is the same however it's sliced; larger chunks only save re-reading the weights for each extra step.
- **Short prompts' TTFT doesn't move.** At 1.29 requests/s and above, their p95 is 2.3 to 2.5 s under every limit: they wait for a long prompt's prefill, however it's chunked. Letting short prompts go first is a scheduling policy, not a chunk size, and wasn't tested here.
- **Every rate misses the SLO** on TTFT p95, by design: one request in ten needs about 1.8 s of prefill alone, so p95 falls among them.
- **For streaming chat with occasional long prompts, 512 gives the smoothest streams,** at 5 to 13% more TTFT for the long prompts. It wasn't tested on the normal workload, so the best configuration keeps vLLM's default.
