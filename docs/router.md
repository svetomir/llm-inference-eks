# The llm-d router against a plain Service

The llm-d router stretch: across two vLLM replicas, does a prefix-aware router serve the best configuration (Qwen3-8B-AWQ with an FP8 KV cache, `docs/optimizations.md`) cheaper within the SLO than a Kubernetes Service? It also follows up the failure test, where a Service balanced connections rather than requests and a replacement replica got no traffic (`docs/failure-test.md`).

**Results: to come from the comparison session.**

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
- **On a Graviton spot node,** like the benchmark jobs: both images are multi-arch. Karpenter isn't allowed to move the pod mid-test; a spot interruption still could.
- **The `vllm` Service stays.** Both ways in reach the same two pods, so a session can switch between them per test.

## The routing profile

The EPP's plugins are set in the Argo CD app. This one is llm-d's documented pairing for decode-bound workloads: a prefix-affinity filter keeps only the replicas that already hold the request's prefix, and the replica with the fewest requests in flight among them gets it. This workload is decode-bound: past its limit it fails the SLO on time per output token first. llm-d's own baseline profile pairs the same filter with a scorer that counts prefill tokens in flight, for prefill-bound workloads.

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

Block *i* comes from its own seed (block 0 is the `@shared-prefix` block), and each request's block from the sample's seed, so both ways in get identical requests.

**Whether routing by prefix can matter depends on whether one replica's cache holds every prefix.** Between two uses of a prefix, a replica keeps its 960 cacheable tokens (15 blocks of 64) while it also caches about 650 tokens of every other request it serves: the rest of its prompt and its output. That's about 1,600 tokens per prefix it serves, plus about 26,000 held by the ~45 requests running at 3 requests/s, against 165,888 tokens of KV cache:

| | Through the Service (each replica sees every prefix) | Through the router (each prefix on one replica) |
| --- | --- | --- |
| 8 prefixes | ~39,000 tokens: fits | ~33,000: fits |
| 128 prefixes | ~231,000: doesn't fit | ~128,000: fits |

So with 8 prefixes both ways in should hit the cache equally, and the router can only lose, by unbalancing the replicas. With 128, the Service's replicas evict prefixes before they come back, and the router's shouldn't. The router's own index sets the upper end: it sized itself from vLLM's 2,592 cache blocks, and 64 prefixes per replica fill about 2,200 of them, counted in pseudo-tokens; 192 wouldn't fit.

## Method

- **Same two nodes, same samples.** Two g6.xlarge on-demand nodes in one session, one replica each. For each workload, the Service's test runs first, then the router's, with the same seeded samples. Labels: `awq-kv-fp8-x2-service` and `awq-kv-fp8-x2-router`, with `@multi-prefix` and `@multi-prefix-128` for the workloads.
- **KEDA held at two replicas** for the session (`minReplicaCount: 2`), so neither replica goes in a lull between tests.
- **Measured:** the concurrency sweep (random workload), the SLO test for each workload (random arrivals, judged on delivered load), and for every level the requests each replica served and the share of prompt tokens served from vLLM's prefix cache (`bench/routing.csv`, from vLLM's counters in Prometheus). Cost per 1M output tokens counts both GPU nodes; the router's pod adds about 1.5 vCPU of a spot Graviton node, which isn't priced.
- **New prompts for every run.** vLLM's prefix cache keeps a run's prompts, and a second run of the same sample on the same pods found them there: the first router sweep, straight after the Service's, hit 33 to 78% of its prompt tokens on the random workload, against 0 for the Service. Its rows stay in the CSVs (2026-12-10, 09:20 to 09:24 UTC) but aren't used. Every run since has its own `--prompt-set`: other words with the same lengths, arrival times and blocks.
- **Lost logs.** A job's log lives on its node. One run's log was lost because the laptop slept through the job's end, after which Karpenter removed the node; that run was repeated. AWS reclaimed the spot `cpu` node under the `lru4096` run's job during its last rate (6.5 requests/s, past the limit), and Karpenter evicted the pod; its other five rates are in the CSVs from the log streamed during the run. The jobs now carry `karpenter.sh/do-not-disrupt`, which stops Karpenter's own consolidation but not a spot interruption.
- **Warm caches.** vLLM's caches and the router's record of where each prefix went carry over between tests, so each multi-prefix test starts at a low rate that brings them to the workload's steady state.
- **Noise.** The rates around each limit run twice more on both ways in: near-identical runs on one node differed by up to 15% at a single rate (`docs/sglang.md`).
- **No quality check:** routing doesn't change the math.
- **Failure test behind the router:** as in `docs/failure-test.md`, with two replicas and the probe sending through the router.

Runbook: `serving/README.md`, "Router".
