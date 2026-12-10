# The llm-d router against a plain Service

The llm-d router stretch: across two vLLM replicas, does a prefix-aware router serve the best configuration (Qwen3-8B-AWQ with an FP8 KV cache, `docs/optimizations.md`) cheaper within the SLO than a Kubernetes Service? It also follows up the failure test, where a Service balanced connections rather than requests and a replacement replica got no traffic (`docs/failure-test.md`). Measured on 2026-12-10, on two g6.xlarge on-demand nodes ($1.61 an hour together), one replica each.

**When the prompts' prefixes don't all fit in one replica's cache, the router fits 30% more load within the SLO on the same two GPUs, at 23% less per output token: $0.364 against $0.473 per 1M, with 128 prefixes of ~1,000 tokens. With its prefix index sized for this text, 43% more load at $0.332, though that last step is within the noise.** With no shared prefixes, or 8 that every replica holds anyway, both ways in reach the same limit; the router only lowers TTFT p95, by up to 29%. When a replica is lost, the router loses the same requests in flight as the Service (3 of 900), but a replacement gets its share of the traffic from the moment it's ready.

| Workload | Service: highest load within the SLO (lowest missed) | Router | $ per 1M output tokens, Service → router |
| --- | --- | --- | --- |
| random, no shared prefix | 7.21 requests/s (7.61) | 7.21 (7.61) | 0.242 → 0.242 |
| `@multi-prefix`: 8 prefixes | 5.90 (6.49) | 5.90 (6.49) | 0.296 → 0.296 |
| `@multi-prefix-128`: 128 prefixes | 3.69 (4.23) | 4.79 (5.26) | 0.473 → **0.364** |
| the same, router's index sized for the text | | 5.26 (5.90) | 0.473 → 0.332 |

Loads are delivered requests per second, as AGENTS.md asks; costs count both GPU nodes.

## Setup

The router is llm-d-router v1.1.0, from llm-d v1.1.0 (released 2026-12-07), in standalone mode: the `llm-d-router-standalone` Helm chart, synced by Argo CD from `platform/apps/templates/serving-router.yaml`. The Gateway API Inference Extension moved its full Endpoint Picker to llm-d in v1.6.0 and now holds only the API and its CRDs, so llm-d's picker is the one to run.

```mermaid
flowchart LR
  client["Client<br/>(load-test job)"] -- ":8081" --> envoy
  subgraph pod["llm-d-router-epp pod (cpu node)"]
    envoy["Envoy"] <-- "ext_proc: which replica?" --> epp["Endpoint Picker"]
  end
  envoy -- "each request" --> a["vLLM replica A"]
  envoy -- "each request" --> b["vLLM replica B"]
  epp -. "pods by label, /metrics" .-> a
  epp -. "pods by label, /metrics" .-> b
  svc["vllm Service"] -. "each connection" .-> a
  svc -. "each connection" .-> b
```

- **One pod, two containers.** Envoy receives each request and asks the Endpoint Picker (EPP), over `ext_proc`, which replica to send it to. The EPP answers with a header naming the pod, and Envoy forwards the request there. Clients keep their connections to Envoy; the choice is made per request.
- **No Gateway API, no InferencePool, no service mesh.** The EPP finds the vLLM pods by their `app: vllm` label (`--endpoint-selector`), and in that mode starts none of its CRD controllers. The chart renders a Deployment, two Services, two ConfigMaps, a ServiceAccount with a namespaced Role, and a ServiceMonitor, nothing cluster-wide, so nothing in it depends on EKS 1.37.
- **vLLM is unchanged.** llm-d v1.1.0 is built and tested against vLLM v0.34.0, the version served here, which exports every metric the EPP reads by default: requests waiting and running, KV cache usage, and `vllm:cache_config_info`, from which the EPP sizes its prefix index. Only llm-d's precise prefix scorer would need more: vLLM's KV cache events and exact token IDs. The scorer used here works without them.
- **On a Graviton spot node,** like the benchmark jobs: both images are multi-arch. Its requests (1.5 vCPU) cost about $0.02 an hour, which the $ per 1M figures leave out. Karpenter isn't allowed to move the pod mid-test; a spot interruption still could.
- **No measurable cost per request.** One request at a time, TTFT p50 was 122 ms through the router and 127 ms through the Service. The filter took 5 µs per request on average.
- **The `vllm` Service stays.** Both ways in reach the same two pods, so a session can switch between them per test.

## The routing profile

The EPP's plugins are set in the Argo CD app. This one is llm-d's documented pairing for decode-bound workloads: a prefix-affinity filter keeps only the replicas that already hold the request's prefix, and the replica with the fewest requests in flight among them gets it. This workload is decode-bound: past its limit it fails the SLO on time per output token first. llm-d's own baseline profile pairs the same filter with a scorer that counts prefill tokens in flight, for prefill-bound workloads. llm-d adds a `utilization-detector` filter by itself, which drops replicas it judges saturated; vLLM queues almost nothing below the SLO limit, so it shouldn't act there.

The filter's defaults are calibrated for Qwen3-32B on two H100s. Each value here comes from this project's measurements, as llm-d's calibration guide asks:

| Setting | Default | Here | Why |
| --- | --- | --- | --- |
| `affinityThreshold` | 0.80 | 0.6 | The share of a prompt that must be cached on a replica for it to count. A cached ~1,000-token prefix covers at most 0.686 of a multi-prefix prompt, so the default would never match |
| `peakPrefillThroughput` | 15,928 tokens/s | 3,300 | The L4's prefill speed: 1,398 tokens in 430 ms at concurrency 1, with caching off (`docs/optimizations.md`) |
| `maxTTFTPenaltyMs` | 18,000 | 2,000 | How much worse a replica's estimated TTFT may get before a prefix leaves it: the SLO's 2 s |

The EPP counts tokens without a tokenizer: it packs the prompt's bytes into 4-byte pseudo-tokens, in blocks of 64. This workload's text runs about 6.25 bytes per real token, so the 1,000-token block is ~1,570 pseudo-tokens of a ~2,180-token prompt, 0.686 of it once rounded down to whole blocks.

What this profile does with a prefix: the first request that carries it goes to the less busy replica, and later ones follow it there. It leaves only when that replica's backlog of prompts still to prefill would cost 2 s more than the other's. A replica that decodes more requests than the other, but prefills quickly, keeps its prefixes.

## Workloads

| Workload | Prompts | What it tests |
| --- | --- | --- |
| random | ~400 tokens, nothing shared | Balancing per request against per connection, and the cost of the extra hop |
| `@multi-prefix` | One of 8 blocks of ~1,000 tokens, picked at random, before the same prompts | Few prefixes: whether keeping each on one replica unbalances the load |
| `@multi-prefix-128` | One of 128 such blocks | Many prefixes: whether keeping each on one replica saves prefill |

Block *i* comes from its own seed (block 0 is the `@shared-prefix` block), and each request's block from the sample's seed, so both ways in get the same blocks in the same places.

**Whether routing by prefix can matter depends on whether one replica's cache holds every prefix.** Between two uses of a prefix, a replica keeps its 960 cacheable tokens (15 blocks of 64) while it also caches about 650 tokens of every other request it serves: the rest of its prompt and its output. That's about 1,600 tokens per prefix it serves, plus what the running requests hold, against 165,888 tokens of KV cache. Estimated before the session, with ~26,000 tokens for running requests:

| | Through the Service (each replica sees every prefix) | Through the router (each prefix on one replica) |
| --- | --- | --- |
| 8 prefixes | ~39,000 tokens: fits | ~33,000: fits |
| 128 prefixes | ~231,000: doesn't fit | ~128,000: fits |

The estimate held in direction, but running requests held more than assumed: about 30% of a replica's cache through the router at 4.23 requests/s, not 16%, because each running request's prefix counts as in use too.

## Method

- **Same two nodes, same arrivals.** For each workload, the Service's test ran first, then the router's, with the same seeded arrival times. Labels: `awq-kv-fp8-x2-service` and `awq-kv-fp8-x2-router`, `awq-kv-fp8-x2-router-lru4096` for the sized index, with `@multi-prefix` and `@multi-prefix-128` for the workloads.
- **KEDA held at two replicas** for the session (`minReplicaCount: 2`), so neither replica went in a lull between tests.
- **Measured:** the concurrency sweep (random workload), the SLO test for each workload (random arrivals, judged on delivered load), and for every level the requests each replica served and the share of prompt tokens served from vLLM's prefix cache (`bench/routing.csv`, from vLLM's counters in Prometheus). The EPP's own counters show how often its filter kept a request on the replica holding its prefix.
- **New prompts for every run.** vLLM's prefix cache keeps a run's prompts, and a second run of the same sample on the same pods finds them there: the first router sweep, straight after the Service's, hit 33 to 78% of its prompt tokens on the random workload, against 0 for the Service. Its rows stay in the CSVs (2026-12-10, 09:20 to 09:24 UTC) but aren't used. Every run since had its own `--prompt-set`: other words with the same lengths, arrival times and blocks.
- **Warm caches.** vLLM's caches and the router's record of where each prefix went carry over between tests, so each multi-prefix test started at a low rate that brought them to the workload's steady state. The Service's first 128-prefix run missed at 3.45 requests/s on TTFT for that reason (hit rate 0.32); its second run, at lower rates, passed there warm.
- **Lost logs.** A job's log lives on its node. One router run on 8 prefixes was lost when the laptop lost its connection until after the job had ended and its node had gone; it was repeated. AWS reclaimed the spot `cpu` node under the `lru4096` run's job during its last rate (6.5 requests/s, past the limit); its other five rates are in the CSVs from the log streamed during the run. The jobs now carry `karpenter.sh/do-not-disrupt`, which stops Karpenter's own consolidation, and run on on-demand nodes, out of reach of a spot interruption.
- **Noise, one sample per rate.** Near-identical runs on one node differed by up to 15% at a single rate (`docs/sglang.md`), and no rate was repeated. The results below call a difference real only when it's larger than that or holds across several rates.
- **No quality check:** routing doesn't change the math.

## Results

### Bursts (concurrency sweep, random workload)

| Concurrency | Requests per replica, Service → router | Output tokens/s | TTFT p95 | $ per 1M output tokens |
| --- | --- | --- | --- | --- |
| 1 | 0/10 → 5/5 | 46.5 → 46.5 | 130 → 127 ms | 9.615 → 9.615 |
| 4 | 5/5 → 4/6 | 152.0 → 150.5 | 255 → 256 ms | 2.942 → 2.971 |
| 16 | 12/20 → 17/15 | 582.1 → 603.2 | 1.16 → 1.06 s | 0.768 → 0.741 |
| 32 | 42/22 → 32/32 | 888.0 → 1,009.2 | 2.44 → 1.87 s | 0.504 → 0.443 |
| 64 | 64/64 → 64/64 | 1,476.5 → 1,465.2 | 3.71 → 3.75 s | 0.303 → 0.305 |

- **The Service splits connections, not requests.** One request at a time, the client reused one connection, and all 10 requests went to one replica. At concurrency 32, 64 connections opened at once landed 42/22, and the busier replica held the pair back: the router's even split delivered 13.6% more, about what two replicas at 16 each deliver (2 × 508.7 tokens/s, `docs/sglang.md`).
- **Where the Service happened to split evenly, at 64, the two tie.** How a burst's connections land is chance.

### Random arrivals, no shared prefix

| Delivered requests/s | Busiest replica's share, Service → router | TTFT p95 | Time per output token p50 | Within the SLO |
| --- | --- | --- | --- | --- |
| 4.79 | 0.520 → 0.500 | 418 → 366 ms | 36.3 → 36.6 ms | both |
| 5.90 | 0.510 → 0.501 | 506 → 421 ms | 44.3 → 44.1 ms | both |
| 6.49 | 0.518 → 0.500 | 719 → 510 ms | 60.8 → 59.6 ms | both |
| 7.21 | 0.521 → 0.501 | 884 → 676 ms | 99.1 → 95.8 ms | both |
| 7.61 | 0.508 → 0.500 | 820 → 708 ms | 111.1 → 108.4 ms | neither |
| 7.86 | 0.507 → 0.501 | 873 → 799 ms | 111.1 → 112.5 ms | neither |

- **The same limit: 7.21 requests/s at $0.242 per 1M, 3.6 per replica.** One replica's limit was 3.45 on another session's node, so two replicas cost about the same per token as one.
- **The router lowered TTFT p95 by 8 to 29% at every rate,** by sending each new request to the replica with fewer in flight. Time per output token, which sets the limit, moved by 3% or less.
- **Under steady random arrivals the Service splits evenly anyway** (51–52% on the busier replica): with ~100 requests in flight, the client holds enough connections that they spread out.

### Eight prefixes

| Delivered requests/s | Busiest replica's share, Service → router | TTFT p95 | Time per output token p50 | Within the SLO |
| --- | --- | --- | --- | --- |
| 4.23 | 0.594 → 0.521 | 567 → 469 ms | 49.1 → 40.2 ms | both |
| 4.11 | 0.604 → 0.522 | 582 → 462 ms | 49.8 → 41.0 ms | both |
| 4.79 | 0.522 → 0.523 | 645 → 594 ms | 50.9 → 48.5 ms | both |
| 5.26 | 0.547 → 0.500 | 739 → 692 ms | 70.6 → 60.4 ms | both |
| 5.90 | 0.522 → 0.511 | 873 → 719 ms | 87.7 → 84.7 ms | both |
| 6.49 | 0.506 → 0.523 | 1,120 → 1,114 ms | 144.6 → 140.2 ms | neither |

- **The same limit: 5.90 requests/s at $0.296.** Both ways in served 68.7% of prompt tokens from the cache, the most these prompts allow (960 of 1,398 tokens). Each Service replica keeps all 8 prefixes, which costs it about 8,000 tokens of cache.
- **The router kept each prefix on one replica, without a hotspot.** Its filter kept 7,556 requests on the replica holding their prefix and let go once for load, across two runs. The first request for each prefix went to the less busy replica, so the 8 landed 4/4 and the busier replica took at most 52%.
- **At low rates the Service split unevenly** (59–60% on one replica at 4.1 to 4.2 requests/s, with fewer connections open), and its time per output token was 18% higher there. Near the limit both were balanced.

### 128 prefixes

| Delivered requests/s | Prompt tokens from cache: Service / router / sized index | Time per output token p50 | TTFT p95 | Within the SLO |
| --- | --- | --- | --- | --- |
| 3.45 | 0.47 / 0.57 / 0.57 | 62.3 / 46.0 / 44.5 ms | 1,094 / 807 / 757 ms | all |
| 3.69 | 0.44 / – / – | 74.6 / – / – ms | 1,246 / – / – ms | Service |
| 4.23 | 0.46 / 0.61 / 0.64 | 110.3 / 58.1 / 54.4 ms | 1,769 / 892 / 776 ms | router, sized index |
| 4.79 | 0.46 / 0.61 / 0.65 | 152.4 / 69.4 / 72.3 ms | 1,955 / 925 / 779 ms | router, sized index |
| 5.26 | 0.46 / 0.61 / 0.64 | 223.5 / 100.5 / 88.5 ms | 18.7 / 1.1 / 1.1 s | sized index |
| 5.90 | – / 0.62 / 0.65 | – / 152.7 / 133.0 ms | – / 1.6 / 1.1 s | none |

The Service's 3.45 row is from its second run, with warm caches.

- **The router's limit is 4.79 requests/s at $0.364 per 1M; the Service's is 3.69 at $0.473.** The brackets don't overlap (3.69 to 4.23 against 4.79 to 5.26), and at 4.23 and 4.79 the router passed with time per output token about half the Service's.
- **Through the Service, each replica saw all 128 prefixes and evicted about a third before they came back:** 44–47% of prompt tokens from the cache, against the 68.7% ceiling. Every miss re-prefilled a ~1,000-token block.
- **The misses compound.** Prefill slows decoding, so requests take longer and more run at once; they hold more of the cache, which leaves less for the prefixes waiting to come back. At the same load the Service's running requests held about twice as much of each replica's cache as the router's:

  | Delivered requests/s | Share of the KV cache held by running requests (peak, per replica): Service | Router | Sized index |
  | --- | --- | --- | --- |
  | 3.69 | 0.40–0.42 | | |
  | 4.23 | 0.53–0.60 | 0.30–0.31 | |
  | 4.79 | 0.76–0.95 | 0.46–0.49 | |
  | 5.26 | | | 0.60–0.74 |
  | 5.90 | | | 0.78–0.84 |

- **vLLM preempted nothing at any of these rates.** Preemption started only past the limits, where running requests filled the whole cache (29 to 44 per replica in the runs that went to 5.26 and beyond). It follows overload; it isn't what sets the limit.

### The router's prefix index

The router reached 61% of prompt tokens from the cache, not the 68.7% ceiling, because it forgot where some prefixes were. Of its 3,602 decisions on 128 prefixes:

| Outcome | Index sized by llm-d | Index sized for this text |
| --- | --- | --- |
| Kept on the replica holding the prefix | 2,950 (82%) | 3,391 (94%) |
| No replica known to hold it | 580 (16%) | 189 (5%) |
| Moved off it for load | 72 (2%) | 22 (0.6%) |
| Prompt tokens from cache | 0.61 | 0.64 |

- **Only about 130 requests had no match to expect:** the first one for each prefix, plus two warm-up requests. The other ~450 went to prefixes the router had placed and since dropped from its index, so they went by load alone, often to the replica without the prefix: a miss, and a second copy taking cache room.
- **llm-d sizes the index from vLLM's block count but counts it in its own 4-byte pseudo-tokens.** vLLM reports 2,592 blocks of 64 tokens; the index took 2,592 blocks of 64 pseudo-tokens, about 64% of what each replica actually caches of this text. Every request's own prompt passes through the index too, so a prefix left unused for about twice its average gap drops out: about e⁻², 13.5% of requests, against 12.5% measured.
- **Sized for the text (`autoTune: false`, `lruCapacityPerServer: 4096`: 165,888 tokens × 1.56 ÷ 64), the router forgot a third as often,** served 64% of prompt tokens from cache, and passed at 5.26 requests/s: $0.332 per 1M, 43% more load than the Service at 30% less per token. The first configuration had missed 5.26 by 0.5 ms (100.5 against 88.5 ms), so that one step is within the noise; the higher hit rate isn't. The setting stays in `serving-router.yaml`.

### Losing a replica

The failure test from `docs/failure-test.md`, with two replicas, the probe sending one request per second through the router, and the instance under one replica terminated 5 minutes 30 seconds in (`bench/failure.csv`, config `awq-kv-fp8-x2-router`):

| | Through the Service (2026-12-06) | Through the router |
| --- | --- | --- |
| Requests failed | 3 of 900 (0.33%) | 3 of 900 (0.33%) |
| What failed | the 3 streaming on the lost replica | the 3 streaming on the lost replica, sent 4 to 0 s before the kill |
| Replacement ready after the kill | 6 min 38 s | 9 min 34 s: the new node took 4 min 14 s to arrive |
| Traffic to the replacement once ready | none, for the last 6 min 12 s | half: 60 of 120 requests |

- **The router doesn't save requests in flight.** Retrying them belongs in the client or in a gateway that retries; the probe doesn't retry.
- **It stopped sending to the lost replica at once,** and added the replacement within a second of its becoming ready (16:02:48 UTC in the EPP's log).
- **The probe ended 4 seconds before the replacement was ready,** so a 2-minute top-up at 1 request/s through the router ran afterwards: the replacement took 60 of the 120. It was a fresh client, which through the Service could also have reached the new replica (17 of 20 on 2026-12-06). What settles it for a client that keeps its connections open is the sweep: through the router, one connection's 10 requests split 5/5, where through the Service they all went to one replica.

## What it means

- **A prefix-aware router pays when the prefixes in use don't fit in one replica's cache alongside its running requests.** Here that meant 128 prefixes of ~1,000 tokens on two L4s: 30 to 43% more load within the SLO, 23 to 30% less per token. With the prefixes fitting everywhere, or none shared, it doesn't move the limit. Many system prompts, tenants, or multi-turn conversations in parallel are the case where it pays.
- **Balancing per request lowers latency even when it doesn't add capacity.** TTFT p95 fell at almost every rate on every workload, and the Service's uneven splits, in bursts and at low load, disappear. The limit didn't move on those workloads because at the limit the Service had enough connections open to split evenly.
- **Out of the box, llm-d's settings didn't fit this setup.** The default threshold would never have matched these prompts, the prefill speed and TTFT penalty are an H100's and an 18 s SLO's, and the auto-sized index is too small for prompt text that the tokenizer-free estimate turns into more pseudo-tokens than real ones. Each value came from a measurement.
- **It closes the failure test's open thread.** A replica that joins later, after a scale-out or a replacement, gets traffic from clients that keep their connections open, because those connections end at Envoy.
- **It costs one small pod:** 1.5 vCPU on a Graviton spot node, about $0.02 an hour against the GPUs' $1.61. Like Prometheus, it runs on a spot node; a spot interruption takes the router down until Karpenter replaces the node, while the `vllm` Service keeps working.
- **Limits of the test:** random words rather than real text, prefixes equally popular (real traffic is skewed, which could make a popular prefix's replica a hotspot), one session, and one sample per rate.

Raw rows: `bench/results.csv`, `bench/slo.csv` and `bench/routing.csv`, configurations `awq-kv-fp8-x2-*`; the failure test in `bench/failure.csv` and `bench/failure/`. Runbook: `serving/README.md`, "Router".
