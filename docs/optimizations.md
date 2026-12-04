# Optimizations

Weekend 4: each run changes one setting from the BF16 baseline (`docs/baseline.md`) or from the best configuration so far. Every run uses the same g6.xlarge (one NVIDIA L4, on-demand, $0.8048 an hour) and vLLM v0.34.0.

Each configuration gets three measurements:

- **Concurrency sweep** (`bench/results.csv`): N requests in flight at 1, 4, 16, 32 and 64.
- **SLO test** (`bench/slo.csv`): requests arrive at random (Poisson) at rising rates.
- **Quality check** (`bench/quality.csv`): GSM8K, whenever the math changes.

The SLO is TTFT p95 ≤ 2 s and time per output token p50 ≤ 100 ms. A configuration's result is its $ per 1M output tokens at the highest arrival rate that meets both.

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
- **Quality:** 91.6% on GSM8K against BF16's 94.4% and 93.2%. Against BF16 it lost 6 problems and gained 2, McNemar p = 0.29: no measurable loss.
