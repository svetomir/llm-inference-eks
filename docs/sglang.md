# SGLang against vLLM

The SGLang stretch: does a second engine serve the best configuration cheaper? SGLang v1.0.0 served the same weights as vLLM's best configuration, Qwen3-8B-AWQ with an FP8 KV cache, on the same g6.xlarge (one NVIDIA L4, on-demand, $0.8048 an hour), in one session on 2026-12-09.

**With one flag changed from its defaults, SGLang ties vLLM: $0.253 per 1M output tokens within the SLO, the same limit (3.45 requests/s passed, 3.69 missed), and the same GSM8K accuracy within chance.** With its defaults it loses one rate step ($0.257 at 3.39). It starts slower, and its time per output token stays higher near the limit. Nothing here is a reason to switch engines for this workload.

## Method

Each configuration got the usual three measurements (`docs/optimizations.md`): the concurrency sweep, the SLO test (random arrivals, judged on delivered load), and GSM8K when the math changes.

Only numbers from the same GPU node compare. The same vLLM configuration at the same delivered load measured a time per output token (p50) of 92, 56 and 77 ms on three sessions' nodes, more than the gap between the engines. So the session capped the GPU NodePool at one GPU, ran vLLM's tests first (labelled `awq-kv-fp8-ab`), then paused vLLM's ScaledObject at 0 and started SGLang, which landed on the node vLLM had left. The procedure is in `serving/README.md`.

SGLang got the same weights from S3, the same context length (8,192), the same KV cache dtype (`--kv-cache-dtype fp8_e4m3`, the format vLLM's `fp8` uses on NVIDIA) and the same resources (`serving/sglang/deployment.yaml`). Everything else started at SGLang's defaults. What it chose on the L4:

| Setting | SGLang v1.0.0 | vLLM v0.34.0 |
| --- | --- | --- |
| AWQ kernel | Marlin (`awq_marlin`) | Marlin |
| Attention | FlashInfer | FlashInfer |
| KV cache | 133,550 tokens; 5.2 GB of the GPU left unused | 165,888 tokens |
| Prefix cache | on, per token | on, in 64-token blocks |
| Prefill | in chunks of up to 4,096 tokens, each a step of its own | in chunks of up to 2,048 tokens, inside the decode step |
| CUDA graphs | decode up to batch 48; prefill at 50 sizes up to 4,096 tokens (new in 1.0) | captured at start (sizes not recorded) |

## Results

| Run | Highest load within the SLO (lowest missed) | $ per 1M output tokens | Time per token p50 / TTFT p95 at that load |
| --- | --- | --- | --- |
| vLLM (`awq-kv-fp8-ab`) | 3.45 requests/s (3.69) | 0.253 | 77.5 ms / 640 ms |
| SGLang, defaults (`sglang-awq-kv-fp8`) | 3.39 requests/s (3.45) | 0.257 | 96.0 ms / 772 ms |
| SGLang, mixed chunks (`sglang-awq-kv-fp8-mixed-chunk`) | 3.45 requests/s (3.69) | **0.253** | 93.4 ms / 790 ms |
| SGLang, mixed chunks and decode graphs to 128 (`…-mixed-chunk-graph128`) | 3.45 requests/s (3.69) | 0.253 | 95.5 ms / 789 ms |

Time per output token (p50) under random arrivals, at each delivered load:

| Delivered requests/s | vLLM | SGLang, defaults | SGLang, mixed chunks | + decode graphs to 128 |
| --- | --- | --- | --- | --- |
| 3.34 | 55.0 ms | 83.1 ms | 62.2 ms | 64.1 ms |
| 3.39 | 61.9 ms | 96.0 ms | 73.0 ms | 61.7 ms |
| 3.45 | 77.5 ms | 116.6 ms ✗ | 93.4 ms | 95.5 ms |
| 3.69 | 116.9 ms ✗ | 166.3 ms ✗ | 151.6 ms ✗ | 164.2 ms ✗ |
| 4.23 | 158.8 ms ✗ | 208.1 ms ✗ | 196.6 ms ✗ | 190.0 ms ✗ |

✗ misses the SLO. TTFT p95 stayed under 1.2 s for every engine up to 3.69 requests/s. SGLang with its defaults also passed at 2.34 and 2.44 (TTFT p95 under 360 ms).

The concurrency sweep, vLLM → SGLang with its defaults (requests start together, so TTFT here measures a burst):

| Concurrency | Output tokens/s | TTFT p50 | Time per output token p50 | $ per 1M output tokens |
| --- | --- | --- | --- | --- |
| 1 | 46.6 → 47.4 | 124 → 127 ms | 21.1 → 20.6 ms | 4.797 → 4.716 |
| 4 | 144.5 → 144.6 | 478 → 536 ms | 21.7 → 21.5 ms | 1.547 → 1.546 |
| 16 | 508.7 → 488.2 | 1.28 → 1.69 s | 26.5 → 26.3 ms | 0.439 → 0.458 |
| 32 | 744.3 → 684.3 | 1.77 → 2.99 s | 35.8 → 35.1 ms | 0.300 → 0.327 |
| 64 | 931.4 → 844.1 | 1.87 → 5.67 s | 60.8 → 53.8 ms | 0.240 → 0.265 |

Neither tuned run moved the sweep by more than 1% in throughput ($0.266 and $0.264 at concurrency 64).

- **One request at a time, the engines are the same:** about 21 ms per output token each.
- **Under a burst, SGLang decodes as fast but admits more slowly.** At concurrency 64 its time per output token is lower than vLLM's, but its TTFT p50 is three times higher and it delivers 9% fewer tokens per second.
- **Under random arrivals, SGLang's time per output token was 42 to 55% higher with its defaults,** enough to fail at 3.45 requests/s. That's the measurement the SLO is judged on, and the next section explains it.

## Why random arrivals slowed SGLang

SGLang logs every prefill step and every 40th decode step, with the number of requests running and whether the step used a CUDA graph. At 3.45 requests/s delivered, with its defaults:

- **Each arriving request got a prefill step of its own.** In 90 s there were 244 prefill steps, almost all for a single request, while up to 120 requests were decoding (86 to 120 once the load had built up). Each of those steps paused every running request. vLLM fits new requests' prefill into the decode step instead, so running requests keep generating. In the sweep, requests arrive in waves and few prefill steps run, which is why SGLang kept up there.
- **Decode ran without CUDA graphs.** SGLang captures them up to batch 48 on the L4, and more requests than that were running.

One setting per run:

- **`--enable-mixed-chunk` fitted prefill into the decode step, as vLLM does.** Time per output token fell 20 to 25% at 3.34 to 3.45 requests/s, and 3.45 went from failing to passing. Fewer requests were in flight at once (80 to 98 once the load had built up, against 86 to 120), because each finished sooner. The startup log confirmed nothing else changed (the overlap scheduler stayed on). It's kept in `serving/sglang/deployment.yaml`.
- **`--cuda-graph-max-bs-decode 128`, on top, made no measurable difference.** The log showed 168 of 180 logged decode steps using graphs, up to 103 requests at once, but time per output token moved by −15% to +8%, both ways. At these batch sizes the GPU's work dominates each step, so the launch overhead graphs remove hardly shows. Not kept.

The graph run doubles as a noise check: two near-identical setups on one node differed by up to 15% at a single rate. The mixed-chunk gain is larger than that and points the same way at all three rates. The remaining gap to vLLM (0 to 23% at the passing rates, 21 to 23% at 3.45 in both runs) is about the size of the noise, so it's real at 3.45 but its size is uncertain. SGLang has less headroom at the limit: 93 to 96 ms at 3.45 against vLLM's 78.

**Past the limit, SGLang queues where vLLM slows.** At 4.23 requests/s its TTFT p95 reached 10.3 s (7.1 to 8.5 s with the tuned settings) against vLLM's 1.0 s. The log showed 207 requests running and 17 to 37 waiting, with the KV cache only 80 to 82% full. SGLang keeps room for the running requests' remaining output before it admits new ones, and its cache is 20% smaller than vLLM's: it set `mem_fraction_static` to 0.684 and left 5.2 GB of the GPU unused. A higher `--mem-fraction-static` is the next thing to try (not run). This is beyond the SLO limit for both engines, so it doesn't change the result.

## Shared prefix

The `@shared-prefix` workload (`docs/optimizations.md`) puts the same ~1,000-token block before every prompt, 1,398 tokens in all. Both engines at their defaults, at the rates where vLLM crosses its limit:

| Delivered requests/s | vLLM: time per token p50 / TTFT p95 | SGLang: time per token p50 / TTFT p95 | Both |
| --- | --- | --- | --- |
| 2.34 | 44.9 ms / 453 ms | 47.5 ms / 346 ms | pass, $0.374 |
| 2.44 | 48.3 ms / 483 ms | 52.3 ms / 392 ms | pass, $0.358 |
| 3.45 | 135.6 ms / 991 ms | 158.9 ms / 782 ms | miss |

- **The same result: $0.358 at 2.44 requests/s for both.**
- **SGLang's cache served more of each prompt:** 72.0% of prompt tokens (998,659 of 1,386,819), against vLLM's 68.7%. SGLang matches prefixes token by token; vLLM in 64-token blocks, so it can reuse only 960 of the 1,398 tokens. That fits SGLang's 19 to 23% lower TTFT p95.
- **Decode cost the same either way:** SGLang's time per output token was 6 to 8% higher at the passing rates, so the cache's advantage didn't move the limit.

## Quality

**93.6% on GSM8K (234 of 250), against vLLM's 94.8% (237) with the same weights.** Against BF16, SGLang lost 7 problems and gained 8 (McNemar p = 1.00); vLLM lost 6 and gained 10 (p = 0.45). Neither differs from BF16 by more than chance, and three problems between two engines is within it too. Greedy decoding doesn't give identical text across engines, because their attention kernels round differently. Two of SGLang's answers hit the 1,024-token limit, against three of vLLM's. Rows: `bench/quality.csv`, per problem in `bench/quality/sglang-awq-kv-fp8/`.

## Start-up

On the node vLLM had left, with the weights not yet copied and the image not on it:

| Stage | SGLang | vLLM (AWQ, `docs/cold-start.md`) |
| --- | --- | --- |
| Weights from S3 | under 1 min | 28 s |
| Image | 4 min 40 s: 16.16 GB from Docker Hub | 3 min 6 s: 10.04 GB from ECR |
| Load | 5 min 18 s | 1 min 46 s |

- **The image pull is node-bound, as vLLM's was:** 58 MB/s from Docker Hub through the NAT gateway, against vLLM's 54 MB/s from ECR. A copy in ECR would save the NAT charge (about $0.73 a pull) but not time, so the image stays on Docker Hub: SGLang runs only in comparison sessions.
- **Most of the load is a new v1.0 feature:** capturing prefill CUDA graphs for 50 token counts took 254 s. Loading the weights took 24 s and the decode graphs 1.6 s. `--disable-prefill-cuda-graph` would skip the capture, at an unmeasured cost to prefill speed (not tested).
- **From no GPU node,** the node launch (about 50 s) comes on top: about 11 minutes, against vLLM's 6 min 28 s. Restarts with the image already on the node took about 6 minutes, 5 of them SGLang's own start.

## Running it

What differs from vLLM, all in `serving/sglang/deployment.yaml`:

- **SGLang listens on 127.0.0.1 by default,** where the probes and the Service can't reach it, so the manifest sets `--host 0.0.0.0`.
- **It reads its API key only from `--api-key`,** so Kubernetes fills the flag from the same secret vLLM uses. SGLang leaves the key out of the settings it logs.
- **It refuses to start on `SGLANG_*` variables it can't parse,** and Kubernetes adds `SGLANG_PORT=tcp://…` and similar variables for the `sglang` Service. `enableServiceLinks: false` turns those off.
- **`/health` runs a one-token generation and waits up to 20 s,** so it's only the liveness probe, with a 25 s timeout. Readiness uses `/ready`, a flag.
- **Requests without a temperature get the model's sampling defaults** (temperature 0.6, from its generation config). The benchmarks and the quality check send temperature 0, so both engines decode greedily.
- **Its metrics are `sglang:` names** (`sglang:num_running_reqs`, `sglang:token_usage`, `sglang:cache_hit_rate`), so the **vLLM serving** dashboard and the SLO alerts don't cover it. The ServiceMonitor scrapes them for Grafana's Explore.

Raw rows: `bench/results.csv` and `bench/slo.csv`, configurations `awq-kv-fp8-ab` (vLLM's rerun on the session's node) and `sglang-awq-kv-fp8*`.
