# Baseline

The numbers every weekend-4 optimization has to beat. One vLLM replica serving Qwen3-8B in BF16 on one NVIDIA L4: g6.xlarge on-demand at $0.8048 an hour (us-east-1, price from OpenCost). vLLM v0.34.0 with its defaults plus `--max-model-len 8192` and `--gpu-memory-utilization 0.90`. Measured 2026-12-04 by `bench/load_test.py`; the raw rows are in `bench/results.csv` (config `baseline-bf16`). A rerun the same afternoon matched within 0.2% on throughput and 1.5% on TTFT p95, and added concurrency 32, which weekend 4 added to the sweep; that row comes from the rerun.

| Concurrency | Output tokens/s | TTFT p50 | TTFT p95 | Time per output token p50 | $ per 1M output tokens |
| --- | --- | --- | --- | --- | --- |
| 1 | 16.5 | 169 ms | 176 ms | 60.2 ms | 13.55 |
| 4 | 50.7 | 561 ms | 570 ms | 64.2 ms | 4.41 |
| 16 | 208.7 | 1.42 s | 2.04 s | 71.3 ms | **1.07** |
| 32 | 276.8 | 1.93 s | 3.97 s | 88.8 ms | 0.81 |
| 64 | 320.6 | 23.8 s | 29.8 s | 94.8 ms | 0.70 |

$ per 1M output tokens = node price per hour / output tokens per hour × 1,000,000.

## What it shows

- **Batching is almost free up to 16 concurrent requests.** Throughput rises 12.6× while each stream slows only from 60 to 71 ms per token. Decoding one token reads all 16.4 GB of weights; the L4 moves about 300 GB/s, so a single stream tops out near 18 tokens/s, and a batch shares each read across its requests.
- **Below 29 requests, TTFT is the time to prefill a burst.** Each level starts N requests at once, and the last of them waits until all N prompts are prefilled. At about 3,100 prompt tokens/s, 16 × 394 tokens take 2.0 s and 32 × 394 take 3.9 s, matching TTFT p95 at both levels. Prefill is compute-bound, so there the 2-second limit is set by the L4's compute, not its memory bandwidth. Traffic that arrives spread out would see lower TTFT at the same concurrency.
- **At 64 the KV cache is the wall.** vLLM fit 2.6 GiB of KV cache, 18,944 tokens. Each request needs up to 650 (394 prompt + 256 output), so about 29 run at once and the rest wait. Time to first token jumps to 24 to 30 seconds, almost all of it queueing.
- **The cheapest rows aren't the usable ones.** $0.70 at concurrency 64 comes with half-minute first tokens, and $0.81 at 32 with 4-second ones. Against a 2-second p95 TTFT limit, the operating point is concurrency 16: $1.07 per 1M output tokens, with a p95 TTFT of 2.04 s and 2.02 s in the two runs.

## On the dashboard

![The vLLM serving Grafana dashboard during the baseline run](images/dashboard-baseline.jpg)

The **vLLM serving** dashboard (`platform/monitoring/dashboards/vllm-serving.json`) during the run, concurrency rising left to right:

- **Queue depth** and **KV cache usage** show the wall: at concurrency 64 about 35 requests run, about 30 wait, and the KV cache sits at 100%.
- **GPU utilization reads 100% for the whole run, concurrency 1 included**, while throughput varies twentyfold. DCGM counts the time any kernel is running, not how much of the GPU it uses, so for memory-bound decoding it says little. Tokens per second and $ per 1M tokens are the useful signals.
- **GPU power** holds at the L4's 72 W limit under load and drops to about 40 W idle.
- **TTFT p95** peaks near 39 s on the panel against 29.8 s measured by the client: Prometheus estimates percentiles from histogram buckets. `bench/results.csv` keeps the client's exact values.

## Quality

**94.4% and 93.2% on GSM8K** in two identical runs (`bench/quality.py`: the first 250 test problems, thinking off, greedy; rows in `bench/quality.csv`). Five problems flipped between the runs, 4 lost and 1 gained, and each flipped answer took a different number of tokens: greedy decoding in a batch isn't bit-exact. McNemar's exact test on that split gives p = 0.38, so a quantized model counts as worse only when its lost-vs-gained split against BF16 is unlikely by chance, about p < 0.05, such as 8 lost and 1 gained. All 14 misses in the first run are wrong answers, not misread ones; the longest answer used 1,002 of the 1,024-token limit.

## SLO test

**Within the SLO up to 0.93 requests/s delivered: $0.94 per 1M output tokens.** Measured with weekend 4's SLO test (random arrivals, `bench/slo.csv`; method in `docs/optimizations.md`). At 0.93 requests/s, TTFT p95 is 440 ms and time per output token 84 ms. At 1.29 delivered, about 30 requests are in flight, past the 29 the KV cache holds: requests queue, and TTFT p95 jumps to 8.0 s while time per output token is still 89 ms.

## What weekend 4 should move

- **FP8 weights** (`Qwen3-8B-FP8`, 8.8 GiB against 15.3) nearly halve the bytes read per token and free about 6.5 GiB for KV cache, which should raise single-stream speed and push the queueing wall well past 29 requests. The embedding and output layers (about 2.3 GiB) stay in BF16, which is why the checkpoint isn't half the size. If vLLM's kernel for its 128×128-block FP8 weights uses the L4's FP8 tensor cores, which run twice the BF16 rate, prefill and so TTFT should speed up too.
- **AWQ 4-bit** (`Qwen3-8B-AWQ`, 5.7 GiB) goes further on both, at some quality cost to check. It computes in 16-bit, so it shouldn't speed up prefill.
- **KV cache and batch settings** (`--gpu-memory-utilization`, `--max-num-seqs`, chunked prefill) trade TTFT against throughput at the knee between 16 and 64. vLLM's startup log says a 4.48 GiB KV cache (`--kv-cache-memory`) would use the whole GPU, against the 2.6 GiB it fit at `--gpu-memory-utilization 0.90`.

## Method

- In-cluster client on a Graviton node, so laptop and Tailscale latency stay out (the same request from a laptop measured 707 ms TTFT, not 169 ms).
- Text completions (`/v1/completions`), so Qwen3's chat template and thinking mode don't apply. Greedy decoding, `ignore_eos`: every request generates exactly 256 tokens.
- 390 random words per prompt from a fixed seed: 394 tokens measured, the same set every run, and no shared prefixes, so prefix caching (on by default) doesn't help.
- Closed loop: at concurrency N, N requests stay in flight. Each level sends max(10, 2N) requests after a 2-request warm-up.
- Caveat: at concurrency 4 the 10 requests end in a half-full round, which understates that level's throughput slightly. Kept as is so later runs compare like with like.
