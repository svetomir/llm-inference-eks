# Autoscaling

KEDA 2.21.1 scales vLLM between 1 and 2 replicas (the GPU NodePool's limit) on the requests it's running, summed across replicas from Prometheus, with a target of 40 per replica (`serving/vllm/scaledobject.yaml`). The best configuration from `docs/optimizations.md` runs about 25 requests at 2.4 requests/s and about 70 at 3.4, near its SLO limit, so 40 adds a replica before the limit. It doesn't scale on the waiting count: with room for about 255 requests in its KV cache, vLLM queues almost nothing even past the limit.

## Burst test

**KEDA added a replica within a minute, but AWS had no g6 capacity for 7.5 minutes, so the second replica was ready 14 minutes in, after the burst had ended.** Measured 2026-12-06 with the SLO test's samples at 3.0, 3.25, 3.5, 3.75, 3.5 and 3.25 requests/s: about 13 minutes of load at 3.34 to 3.69 requests/s delivered, starting on one replica (`bench/slo.csv`, config `awq-kv-fp8-keda`).

| Event | UTC | Minutes after the load began |
| --- | --- | --- |
| Load begins | 15:43:25 | 0 |
| KEDA scales to 2 replicas; the pod is created | 15:44:28 | 1.0 |
| Karpenter's first two node launches fail: `InsufficientCapacityError` | 15:44 to 15:51 | |
| Third launch succeeds (us-east-1d); the pod is scheduled | 15:51:58 | 8.6 |
| Weights downloaded | 15:52:40 | 9.3 |
| Image pulled (about 3 minutes) | 15:55:53 | 12.5 |
| Load ends | 15:56:18 | 12.9 |
| Second replica ready | 15:57:39 | 14.2 |
| KEDA scales back to 1 replica (the new one goes) | about 16:01 | about 17.5 |

- **KEDA reacted in about a minute:** 15-second polling, then the HPA.
- **Waiting for a GPU cost more than the cold start.** g6 nodes are on-demand only here, and on-demand capacity isn't guaranteed: the first two launches failed for lack of it. From scheduling to ready took 5 min 41 s, as in `docs/cold-start.md`.
- **The second replica served none of the 2,432 requests,** and cost about $0.20 of GPU time. Every request went to the first. KEDA removed it about 5 minutes after the load ended, the HPA's default wait before scaling down, after about 3 minutes ready and idle.
- **One replica carried the burst:** within the SLO at 3.34 to 3.45 requests/s delivered (time per output token p50 51 to 63 ms), missing only at 3.69 (113 ms; TTFT p95 0.84 s).
- **The same configuration was faster on today's node than on Dec 4's.** At the same samples, time per output token p50 was 56 ms against 92 at 3.45 requests/s, and 113 against 144 at 3.69. Near capacity, latency magnifies small differences in speed. The comparisons in this project ran on one node within a session; across nodes, allow a margin.

## What it means

- **Scaling on load can't absorb a burst shorter than the time to start a replica:** 6 minutes when AWS has capacity, 14 minutes here. It only helps load that keeps growing.
- **Absorbing bursts takes capacity that's already running:** a spare replica (`minReplicaCount: 2`, another $0.80 an hour), or a lower target that adds one earlier, still minutes late.
- **A replica that does join gets traffic only from new connections.** Clients that keep theirs open stay on the old replicas (`docs/failure-test.md`). Behind the llm-d router, which picks a replica for each request, a new replica gets its share as soon as it's ready (`docs/router.md`).

## A second scale-out (2026-12-08)

**This time AWS had a g6 to sell, and two replicas carried about twice one replica's limit.** During the SLO alert test (`docs/slo.md`), the 3.69 requests/s sample ran about 70 requests on one replica, past the target of 40. KEDA added a second replica at about 12:00 UTC, and it was serving by 12:10, when the next test started.

| Two replicas | Delivered | Time per output token p50 | Within the SLO |
| --- | --- | --- | --- |
| "4.0" sample, three runs | 4.23 requests/s | 32.0 to 35.7 ms | all three |
| "8.0" sample, three runs | 7.86 requests/s | 91.7 to 112.3 ms | two of three |

- **Two replicas, about twice the capacity:** 7.86 requests/s is 3.9 per replica, around one replica's limit; one replica missed at 3.69 the same morning. Each test opens its connections when it starts, so tests that began after the second replica was ready spread across both.
- **The rows price one node.** `bench/load_test.py` takes one g6.xlarge's price, so those rows' `usd_per_1m_output_tokens` is half the true cost: about $0.41 at 4.23 requests/s and $0.22 at 7.86.
- **The scale-down landed during a recovery.** At 12:33:22, about 5 minutes after the load ended, KEDA went back to one replica. Both pods had just been deleted for the availability test, and Kubernetes removes a pod that isn't ready first, so it stopped the one still loading. Service came back on one replica.

## Scale to zero (analysed, not run)

**Not done here: the first request after an idle spell would wait 6 to 14 minutes, against an SLO of 2 seconds to the first token.** KEDA keeps one replica, so a GPU runs from bootstrap to teardown. With the measured numbers, zero saves money only on long idle spells, and then only for clients that can wait minutes.

| | Keep one replica | Scale to zero |
| --- | --- | --- |
| Idle cost | $0.80 an hour: $19 a day, $580 a month always on | none |
| First request after idle | normal (TTFT p95 under 1 s) | 6.5 minutes for a cold start (`docs/cold-start.md`), 14 when AWS lacks g6 capacity |
| Cost of each trip to zero | | about $0.15: KEDA's 5 minutes before scaling down, plus 6.5 minutes of start, both billed |
| Cheaper on idle spells | shorter than about 12 minutes | longer than about 12 minutes |

- **What a client sees at zero depends on what's in front of vLLM.** With only the Service, as now, there's no pod behind it, so connections are refused at once, as in the one-replica failure test. KEDA's HTTP add-on would hold requests and signal demand, but each would wait the full start, so clients need timeouts of 15 minutes or more.
- **It suits work that can wait:** batch jobs, queues, evaluations. Interactive chat needs a replica that's already running.
- **The cheaper middle ground is a schedule:** one replica during working hours, zero otherwise (KEDA's cron scaler). Eight hours on 22 days is $142 a month, against $580 always on.
- **A faster start widens where zero makes sense.** Pulling the image is about 3 of the 6.5 minutes; a node image with vLLM already on it would remove that, leaving about 3.5 minutes. Missing AWS capacity can't be engineered away with on-demand GPUs.
