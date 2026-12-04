# Optimizations

Weekend 4: each run changes one setting from the BF16 baseline (`docs/baseline.md`) or from the best configuration so far. Every run uses the same g6.xlarge (one NVIDIA L4, on-demand, $0.8048 an hour) and vLLM v0.34.0.

Each configuration gets three measurements:

- **Concurrency sweep** (`bench/results.csv`): N requests in flight at 1, 4, 16, 32 and 64.
- **SLO test** (`bench/slo.csv`): requests arrive at random (Poisson) at rising rates.
- **Quality check** (`bench/quality.csv`): GSM8K, whenever the math changes.

The SLO is TTFT p95 ≤ 2 s and time per output token p50 ≤ 100 ms. A configuration's result is the highest arrival rate that meets both, on a 0.25 requests/s grid. Its cost comes from that rate: every request returns 256 tokens, so $ per 1M output tokens = $0.8048 / (rate × 256 × 3,600) × 1,000,000, which is $0.873 divided by the rate. Every configuration sees the same random arrivals at a given rate (fixed seeds).

## Results so far

| Configuration | Change | Highest rate within the SLO | $ per 1M output tokens | GSM8K |
| --- | --- | --- | --- | --- |
| `awq` | AWQ 4-bit weights, vLLM's default Marlin kernel (FP16 math) | 2.75 requests/s | **0.32** | 94.8% |
| `fp8-triton` | FP8 weights, Triton kernel (FP8 math) | 2.5 requests/s (2.75 not run) | 0.35 | 94.4% |
| `fp8` | FP8 weights, vLLM's default Marlin kernel (BF16 math) | 2.0 requests/s | 0.44 | 92.0% (2 runs) |
| `baseline-bf16` | none | not run yet | | 93.8% (2 runs) |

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
- **SLO test: meets the SLO up to 2.0 requests/s, $0.44 per 1M output tokens.** At 2.25 it misses on time per output token, 145 ms, while TTFT p95 is still 1.0 s. Near capacity more requests run at once, and Marlin's BF16 math makes each step slower.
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
- **SLO test: meets the SLO up to 2.5 requests/s, $0.35 per 1M output tokens,** against Marlin's 2.0. From 0.5 to 2.5 requests/s, TTFT p95 stays between 263 and 484 ms (Marlin: 384 to 730 ms), while time per output token rises from 43 to 71 ms. At 2.25 and 2.5, where Marlin's time per token jumps to 145 ms, Triton holds 71 to 74 ms. At 3 requests/s, just past the 2.9 per second the sweep peaked at, the queue grows: TTFT p95 8.7 s and 141 ms per token. With spread-out arrivals TTFT stays far under 2 s until the server runs out of throughput, so the SLO comes down to capacity.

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
- **SLO test: meets the SLO up to 2.75 requests/s, $0.32 per 1M output tokens.** At 2.75, TTFT p95 is 500 ms and time per output token 48.5 ms; at 3.0 both collapse (10.3 s and 194 ms). At 2.5, where FP8 Triton spent 71 ms per token, AWQ spends 49.
- **The KV cache isn't what limits it.** At 2.75 requests/s about 35 requests are in flight (2.75 per second × about 12.6 s each), filling about a fifth of the KV cache. Capacity is set by how long each decode step takes, so a larger KV cache (`--kv-cache-memory`) wouldn't raise it.
- **Quality: 94.8% on GSM8K,** 6 problems lost and 10 gained against BF16 (p = 0.45): no measurable loss on this benchmark. Losses from 4-bit weights tend to show first on harder or long-context tasks, which this check doesn't cover.
- Rates 1.5 and up come from a second run. A quality check overlapped the first run at 1.5 and 1.75 requests/s, and that run's log was lost before the higher rates were saved. Each rate replays the same arrivals from its seed.
