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
- **A replica that does join gets traffic only from new connections.** Clients that keep theirs open stay on the old replicas (`docs/failure-test.md`).
