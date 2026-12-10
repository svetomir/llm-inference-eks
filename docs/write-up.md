# $0.94 → $0.25 per 1M output tokens within a 2 s TTFT p95 SLO

*Serving Qwen3-8B with vLLM on one NVIDIA L4 on AWS EKS: what moved the cost, what didn't, and what broke.*

I built a production-style LLM serving stack on EKS, then spent a weekend making it cheaper per token without letting latency slip. Two changes did most of the work. AWQ 4-bit weights, then an FP8 KV cache, took the load one $0.80-an-hour L4 serves within the latency limit from 0.93 to 3.45 requests per second. That's $0.94 to $0.25 per 1M output tokens, 3.7× cheaper, with no measurable loss on GSM8K.

Everything here was measured, and every number is in the [repository](../README.md): Terraform, manifests, benchmark scripts and the raw CSVs.

## The problem

On a GPU you pay for by the hour, cost per token comes down to one division:

> $ per 1M output tokens = node price per hour / output tokens per hour × 1,000,000

The node price is fixed: a g6.xlarge with one L4 costs $0.8048 an hour on demand in us-east-1. So the only lever is output tokens per hour. But tokens only count if users get them fast enough, so I set a latency limit first:

- **Time to first token (TTFT), p95 ≤ 2 s:** how long a user waits before anything appears.
- **Time per output token, p50 ≤ 100 ms:** at least 10 tokens a second per stream, faster than people read.

The goal: the most output tokens per hour within that limit. The setup is vLLM v0.34.0 serving Qwen3-8B, one replica per L4, and a benchmark client inside the cluster. Each request has a ~400-token prompt and generates exactly 256 tokens.

## Measure with random arrivals, not bursts

My first benchmark was the usual concurrency sweep: keep N requests in flight, for N from 1 to 64. Its TTFT turned out to measure something else. At concurrency 16, all 16 requests start together, and the last one waits for all 16 prompts to be prefilled: 16 × 394 tokens at about 3,100 tokens/s is 2.0 s, exactly the p95 the sweep reported. The sweep was measuring how fast the GPU prefills a burst, and it penalized any change that slowed prefill, even one that served steady traffic better.

Real traffic arrives spread out. So the verdict comes from an SLO test: requests arrive at random (Poisson) at rising rates, the way vLLM's own `bench serve` and MLPerf's server scenario send them. A configuration's result is the highest rate it serves within both limits.

Two details mattered more than I expected:

- **Judge on the load actually delivered.** A random sample's load in the measured window can land 15% off its nominal rate: my "3.0 per second" sample delivered 3.45, more than the "3.25" and "3.5" samples. Pricing from nominal rates first put the result in the wrong place.
- **At a given load, every configuration costs the same per token.** Each request generates 256 tokens, so 3.45 requests/s is 884 tokens/s, $0.25 per 1M, whatever is serving it. Optimizations don't make a token cheaper at a given load; they raise the load that still fits within the SLO.

## The baseline: BF16 runs out of KV cache

Qwen3-8B in BF16 has 16.4 GB of weights. On the L4's 24 GB, at vLLM's default of 90% GPU memory, that leaves a 2.6 GiB KV cache: 18,944 tokens. At 650 tokens a request (394 prompt + 256 output), about 29 requests fit at once.

| BF16 baseline | |
| --- | --- |
| Single stream | 16.5 tokens/s, near the ~18 tokens/s ceiling: every token reads all the weights, at the L4's ~300 GB/s |
| Within the SLO | up to 0.93 requests/s: $0.94 per 1M output tokens |
| First miss | 1.29 requests/s: about 30 requests in flight, past the 29 the cache holds |

At 1.29 requests/s, requests queue for cache. TTFT p95 jumps to 8 seconds while time per output token is still 89 ms: the GPU is decoding fine; new requests just can't get in. The sweep alone would have suggested $0.70 per 1M tokens at concurrency 64, with half-minute first tokens.

Decoding one token on an L4 reads the whole model from memory. Fewer bytes per token means faster decoding and more room for cache, so quantization was the obvious first lever.

## Change 1: 4-bit weights

I tried Qwen's official FP8 checkpoint first, and it taught me to read vLLM's kernel choice before trusting a quantization label.

- **FP8 weights, vLLM's default kernel:** decode 1.8× faster and 3.4× the KV cache. But on the L4 (Ada, SM89), vLLM picked Marlin, which stores weights in FP8 and computes in BF16, and warned about "weight-only FP8": vLLM's default path for these block-scaled FP8 weights has no kernel for Ada yet. Prefill got 20% slower. Within the SLO up to 1.99 requests/s: $0.44.
- **FP8 weights, FP8 math (Triton kernel):** prefill 34% faster than BF16 on the L4's FP8 tensor cores, but single-stream decoding 19% slower than Marlin. Up to 2.38 requests/s: $0.37.
- **AWQ 4-bit weights** (Qwen's official checkpoint, 5.7 GiB): single-stream decoding 2.8× BF16, at 46 tokens/s, and 4.6× the KV cache. Up to 2.44 requests/s: **$0.36**, with 94.8% on GSM8K against BF16's 93.8%.

The pattern: decoding is memory-bound, so weight-only quantization wins there, and FP8 math wins on compute-bound prefill and large batches. The SLO test couldn't separate AWQ from FP8 Triton on capacity: no sample delivered between 2.44 and 3.34 requests/s. At the same load, though, AWQ spent 49 ms per output token against Triton's 71 to 74, and that headroom is what the next change used.

## Change 2: an FP8 KV cache

AWQ didn't fail for lack of cache. At its limit about 31 requests were running, filling under a fifth of the KV cache. It failed because each decode step got too slow. So a bigger cache wouldn't help, but a smaller one might.

Each decode step reads the weights and every running request's keys and values. Near capacity, about 30 requests of about 520 tokens read about 2.6 GB of KV cache per step, beside 4.9 GB of weights: a third of all the bytes. Storing the cache in FP8 (`--kv-cache-dtype=fp8`) halves that third.

- **The gain grows with load:** none for one stream, 8% more throughput at concurrency 16, 14% at 64.
- **Within the SLO up to 3.45 requests/s,** against AWQ's 2.44. It first misses at 3.69, on time per output token (144 ms); TTFT p95 is still under 1 s.
- **$0.25 per 1M output tokens.** The limit lies between 3.45 and 3.69, which puts the gain over BF16 between 2.7× and 4.0×; 3.7× at the measured point.
- **Quality: 94.8% on GSM8K,** the same as AWQ. Against BF16, 6 problems lost and 10 gained, well within chance (McNemar's exact test, p = 0.45). Two BF16 runs differed by 5 problems on their own: greedy decoding in a batch isn't bit-exact.

The caveat: the FP8 cache also switched vLLM's attention backend to FlashInfer, so the run may change two things; the gain's pattern fits the cache. And GSM8K at 250 problems catches large losses, not subtle ones on long contexts.

## What else moved, and what didn't

| Experiment | Result |
| --- | --- |
| Prefix caching, with a shared ~1,000-token system prompt | 2.6× the load within the SLO: $0.36 against $0.94 without caching. Worth it only when traffic shares prefixes. |
| Chunked prefill, with every 10th prompt ~6,000 tokens | The chunk size sets how long other streams stall: 0.2 s at 512 tokens, 0.7 s at the default 2,048, 2 s at 8,192. TTFT barely moves. |
| Spot instead of on-demand (priced, not run: AWS declined my G spot quota) | $0.16 to $0.23 per 1M output tokens, but g6.xlarge is in the worst interruption band, with more than 20% of instances reclaimed a month. Only sensible with a second replica. |
| vLLM image from ECR instead of Docker Hub | The pull stayed at about 3 minutes: it's bound by unpacking 10 GB of gzip layers on the node, not the network. It still saves about $0.45 of NAT traffic per new node. |
| SGLang v1.0 instead of vLLM, on the same node | With one flag changed (mixed chunked prefill), the same limit and cost: 3.45 requests/s, $0.25. With its defaults, one rate step lower: each arriving request's prefill ran as a step of its own and paused every running stream. |
| The llm-d router in front of two replicas, against a plain Service | With 128 prompt prefixes, too many for one replica's cache: 30% more load within the SLO at 23% less per token, because each replica keeps only its own prefixes. With no shared prefix, or 8, the same limit; TTFT p95 dropped by up to 29%. Its default settings didn't fit this setup: each one needed a measured value. |

## What broke

**Losing the GPU node.** With one replica, I terminated the instance under load: 6 min 21 s without service, and 386 of 900 requests failed. Karpenter's interruption handling removed the dead node within 2 seconds; the rest was a cold start. With a second replica, only the 3 requests streaming from the lost one failed. The fix is the boring one: a second replica, $0.80 an hour of insurance.

**The replacement replica got no traffic.** After that run, the new replica sat idle while the survivor served everything. A Kubernetes Service balances connections, not requests, and the OpenAI client keeps its connections open, so it never opened one to the new pod. Requests on fresh connections did reach it: 17 of 20. Balancing per request needs clients that recycle connections, or a layer-7 router in front of vLLM. A later session put the llm-d router there: clients connect to its Envoy, which picks a replica for each request, and in the same test a replacement replica took half the requests as soon as it was ready ([router](router.md)).

**Autoscaling lost to AWS capacity.** Under a 13-minute burst, KEDA asked for a second replica within a minute. AWS then had no on-demand g6 capacity for 7.5 minutes, and the replica was ready 14 minutes in, after the burst had ended. It served none of the 2,432 requests and cost $0.20. Scaling on load can't absorb a burst shorter than the time to start a replica, and that time includes AWS having a GPU to sell. Two days later AWS had one: the second replica was serving within 10 minutes, and two replicas carried 7.86 requests/s, about twice one replica's limit.

**Karpenter moved my monitoring to save a cent.** Mid-test, Karpenter consolidated the spot node under Prometheus to save $0.01 an hour. Prometheus kept its metrics on that node's local storage, so they were lost. Marking Prometheus `do-not-disrupt` stopped that, but also stopped Karpenter from draining the node at teardown, until I bounded the wait with a termination grace period. Each fix to an autoscaler's behaviour needs its exit path checked too.

**Scale to zero didn't make sense.** A cold start takes 6.5 minutes when AWS has capacity: about 50 s for the node, half a minute for the weights, 3 minutes for the image, and nearly 2 minutes to load the model. Zero is cheaper only for idle spells over about 12 minutes, and the first request after one waits minutes against a 2-second SLO. I analysed it and kept one replica.

## How it was built

Terraform builds the AWS side, Argo CD syncs everything inside the cluster from Git, and the EKS API has no public endpoint; kubectl goes over Tailscale. I worked with an AI coding agent under one rule: the agent proposes changes, CI plans and checks them (Checkov, tflint, gitleaks, a Terraform plan on every pull request), and I apply. A hook blocks the agent from running applies or mutating commands.

The SLOs are code too: 99% availability over an hour and the two latency limits are Prometheus rules, unit-tested in CI with synthetic series. A live session confirmed them: the latency alert fired at 3.69 requests/s, and deleting both replicas spent the hour's error budget in 2 min 14 s ([SLOs and alerts](slo.md)).

The cluster is destroyed after every session, so each one starts from Git. A session with one GPU costs about $1.15 an hour.

## What this doesn't show

One GPU type, one 8B model, and synthetic prompts of fixed length. The comparisons ran on one node within a session: the same configuration on another day's node decoded faster near capacity (56 against 92 ms per token at 3.45 requests/s), so allow a margin across nodes. Even on one node, three runs of the same sample at 3.69 requests/s spread from 100 to 119 ms. And this is a test bench, not production traffic.

The details, per experiment: [baseline](baseline.md), [optimizations](optimizations.md), [failure test](failure-test.md), [cold start](cold-start.md), [autoscaling](autoscaling.md), [SLOs and alerts](slo.md), [SGLang](sglang.md), the [llm-d router](router.md), and the [runbook](runbook.md).
