# Failure test

What clients see when the GPU node under vLLM disappears. Measured 2026-12-06 on the best configuration from `docs/optimizations.md` (`awq-kv-fp8`: Qwen3-8B-AWQ with an FP8 KV cache, vLLM v0.34.0), one g6.xlarge on-demand per replica.

GPU nodes are on-demand only (AWS declined the G spot quota), so terminating the instance (`aws ec2 terminate-instances`) stands in for a spot interruption. A spot interruption would give a 2-minute warning; this gives none, so it's the worst case. `bench/failure_probe.py` sends one request per second for 15 minutes through the `vllm` Service from a `cpu` node, with the benchmark's prompts (~400 tokens) and 256 output tokens. It doesn't retry, and it counts a request as failed when no response starts within 5 s or a stream goes silent for 15 s. Summary rows are in `bench/failure.csv`, one record per request in `bench/failure/`. Runbook: `serving/README.md`, "Failure test".

## One replica

**386 of 900 requests failed (42.9%): every request from the kill until a replacement was ready, 6 min 21 s later.**

| Stage | UTC | Seconds after the kill |
| --- | --- | --- |
| Instance terminated | 10:50:58 | 0 |
| Old node removed, replacement pod created | 10:51:00 | 2 |
| New GPU node launched, registered and its GPU ready; pod scheduled | 10:51:49 | 51 |
| Weights downloaded to local NVMe (5.7 GiB) | 10:52:31 | 93 |
| Image pulled and model loaded: pod `Ready` | 10:57:19 | 381 |
| First request to succeed again, sent | 10:57:19 | 381 |

- **Karpenter's interruption handling removed the dead node 2 s after the termination.** It receives EC2's state-change events through the SQS queue set up in weekend 1. Without it, Kubernetes would first wait for the node to be declared unreachable, then, by default, 5 more minutes before replacing its pod.
- **Clients saw a clean outage, not hangs.** 7 requests were in flight on the node or sent in the second before it was removed; their streams went silent and failed at the 15 s timeout. The other 379 failed in a median 5 ms: with no ready pod behind the Service, connections were refused.
- **288 of the 381 s are cold start:** pulling the 10 GB vLLM image from Docker Hub and loading the model. Serving the image from ECR in the region would shorten this outage, and every scale-up from zero.
- **No warm-up penalty after recovery:** the first five requests had a TTFT of 133 to 157 ms, as before the kill.

## Two replicas

**3 of 900 requests failed (0.33%): only those streaming from the lost replica.** The instance was terminated at 11:13:53 UTC (`ip-10-42-79-5`).

- **Only in-flight requests were lost.** The three requests the dead replica was streaming, sent at 11:13:49, :52 and :53, were cut off together about 1.8 s after the termination: their connections closed before the last chunk (`IncompleteStream`). No request after that went to the dead pod: no refused connections, no `NoResponse`. Karpenter removed the node, and with it the pod's endpoint, within seconds, as in the one-replica run.
- **The survivor carried the full load.** Time per output token rose from 22.9 to 25.8 ms (median request from 5.84 to 6.58 s) and median TTFT from 161 to 175 ms; TTFT p95 for the whole run was 185 ms. At 1 request/s one replica runs far below its 3.45 requests/s limit.
- **The replacement replica got no traffic.** It was created 1 s after the kill and was ready at 11:20:31, 6 min 38 s later, about as long as the one-replica run took. In the 6 min 12 s from then to the end of the run, the probe sent 373 requests and none reached it: the survivor's log has 1,198 `POST /v1/completions` lines across both runs, the replacement's has 0, and request times stayed at the one-replica level to the end. Before the kill, the same client had split its requests evenly (about 62 to the replica that died). The reason: a Kubernetes Service balances connections, not requests, and the client reuses its connections. The `openai` client (3.65) keeps idle connections for 5 s; at one request per second each is reused within about a second, so none expires. Its connections to the dead pod closed with the kill, the new ones it opened could only go to the survivor, and it never needed another. A check after the run ruled out the alternative, a replacement the Service couldn't reach: both pods were listed as its endpoints, and of 20 requests sent from a fresh pod, each on a new connection, the replacement got 17.

| | One replica | Two replicas |
| --- | --- | --- |
| Requests failed | 386 of 900 (42.9%) | 3 of 900 (0.33%) |
| What failed | 7 in-flight streams, then every request until a replacement was ready | the 3 in-flight streams on the lost replica |
| Clients without service | 381 s (6 min 21 s) | none |
| Cost while healthy | $0.80 an hour (one g6.xlarge) | $1.61 an hour (two) |

## What it means

- **A second replica is what keeps the service up.** Karpenter's interruption handling only shortens the gap; it can't hide a cold start of 6 minutes. The price is a second GPU at $0.80 an hour, idle most of the time at this traffic. Scaling to zero (weekend 4's last step) is the opposite trade.
- **Clients lose the requests in flight on a lost replica.** Retrying them belongs in the client or in a gateway in front of vLLM; the probe deliberately doesn't retry.
- **A replica added later gets no traffic from clients that keep their connections open,** because the Service only balances new connections. Even balancing per request needs a layer-7 proxy or router in front of vLLM, or clients that recycle their connections. The llm-d router does it (below).

## Two replicas behind the llm-d router (2026-12-10)

The same test, with the probe sending through the llm-d router (`docs/router.md`) instead of the Service, on the router stretch's two nodes. The instance under one replica was terminated 5 min 30 s into the run.

- **The same 3 of 900 requests failed (0.33%):** those streaming on the lost replica, sent in the 4 seconds before the kill. The router stopped sending to it at once.
- **The replacement was ready 9 min 34 s after the kill,** 4 min 14 s of it waiting for a new node, and the router added it within a second. The probe had ended 4 seconds earlier, so a 2-minute top-up through the router followed: the replacement took 60 of the 120 requests.
- **Clients keep their connections to the router's Envoy, which picks a replica for each request,** so a replica that joins later gets its share however long the clients' connections live. In the router's sweep, one connection's 10 requests split 5/5 across the replicas; through the Service, all 10 went to one.
- **In-flight requests are still lost.** Retrying them is a client's or a gateway's job either way.
