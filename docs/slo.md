# SLOs and alerts

**Three SLOs: TTFT p95 ≤ 2 s, time per output token p50 ≤ 100 ms, and 99% availability over an hour.** Prometheus evaluates them from `platform/monitoring/vllm-slo.yaml`, and the **vLLM serving** dashboard shows the error budget and which alerts fire. They cover a session's test windows, not around-the-clock service: the cluster lives for one session.

| SLO | Target | Measured by |
| --- | --- | --- |
| Time to first token, p95 | ≤ 2 s | vLLM's `time_to_first_token_seconds` histogram, over 2 minutes |
| Time per output token, p50 | ≤ 100 ms | vLLM's `request_time_per_output_token_seconds` histogram, per request as `bench/load_test.py` measures it, over 2 minutes |
| Availability | 99% of an hour: 36 s of error budget | the share of 30-second steps in which at least one vLLM replica is ready and under 1% of API requests fail |

The two latency limits are the ones every benchmark in this project is judged against (`docs/optimizations.md`).

## Availability

- **Readiness comes from Kubernetes, not vLLM.** With no ready pod, connections are refused before they reach vLLM, so its own counters would have read the one-replica failure test's 381 s outage as 100% available. The SLI uses kube-state-metrics' count of ready replicas, plus vLLM's `http_requests_total` for a replica that's up but failing (5xx responses).
- **It counts time, not requests.** A 30-second step is good or bad as a whole, so an idle hour counts as available, and a step is bad whether 2% or all of its requests failed.
- **The window starts when vLLM is first ready.** The SLI has no samples until vLLM has been ready once in the past hour, so a session's first cold start (about 6.5 minutes) costs nothing. A replacement's cold start after a lost node does.
- **What the budget means:** losing the only replica's node cost 381 s in the failure test, ten times the hour's 36 s; with two replicas, availability stayed whole.
- **Streams cut off mid-response aren't counted.** They die with their pod, before it can record anything. The two-replica failure test lost 3 such requests that this SLI can't see; counting them needs a client or a gateway that records outcomes.
- **No burn-rate alerts.** Multiwindow burn-rate alerts pace a 30-day budget. An hour's budget is 36 s, shorter than their windows, so the alerts fire on unavailability and on the budget itself.

## Latency

- **Threshold alerts on the SLO's own limits,** each over a 2-minute window and held for a minute, so a single slow burst doesn't fire them.
- **They're estimates from histogram buckets.** TTFT's buckets jump from 1 s to 2.5 s, so a p95 near 2 s is interpolated; 0.1 s is a bucket edge for time per token. The SLO test's client-side figures (`bench/slo.csv`) stay the verdict; the alerts are for watching a session.
- **Where they should fire:** the best configuration first missed the SLO at 3.69 requests/s delivered, on time per output token (144 ms on one node, 113 ms on another), with TTFT p95 still under 1 s.

## Alerts

| Alert | Fires when | Severity | Runbook |
| --- | --- | --- | --- |
| `VLLMUnavailable` | No replica is ready, or 1% or more of API requests fail, for 1 minute | critical | [Losing a GPU node](runbook.md#losing-a-gpu-node) |
| `VLLMErrorBudgetExhausted` | The past hour's availability is below 99% | warning | [Losing a GPU node](runbook.md#losing-a-gpu-node) |
| `VLLMTTFTHigh` | TTFT p95 is above 2 s for 1 minute | warning | [KV cache full or out of memory](runbook.md#kv-cache-full-or-out-of-memory) |
| `VLLMTimePerOutputTokenHigh` | Time per output token p50 is above 100 ms for 1 minute | warning | [At capacity, with room in the cache](runbook.md#at-capacity-with-room-in-the-cache) |
| `VLLMKVCacheFull` | The KV cache is over 95% full with requests waiting, for 2 minutes | warning | [Requests waiting for cache](runbook.md#requests-waiting-for-cache) |
| `VLLMPodUnschedulable` | A vLLM pod has waited over 5 minutes for a GPU node | warning | [GPU pod stuck pending](runbook.md#gpu-pod-stuck-pending) |
| `VLLMPodNotReady` | A vLLM pod over 10 minutes old isn't ready, for 1 minute | warning | [Slow cold start](runbook.md#slow-cold-start) |

Each alert carries its runbook link (`runbook_url`). Alertmanager is off, so alerts notify no one. They show on the dashboard's **Alerts** panel, in Grafana under **Alerting → Alert rules** (data source-managed), and in Prometheus:

```bash
kubectl -n monitoring port-forward svc/kps-prometheus 9090
```

Then http://localhost:9090/alerts. Notifications would need Alertmanager and a receiver, with its webhook URL in Secrets Manager, synced by External Secrets.

## Checking the rules

The rules have unit tests (`platform/monitoring/tests/vllm-slo.test.yaml`): synthetic series for each alert, plus the availability and error-budget arithmetic. They need no cluster. CI runs them on every pull request (`.github/workflows/checks.yml`, job "alert rules"); to run them on a laptop instead:

```bash
brew install prometheus yq
platform/monitoring/tests/check-rules.sh
```

A change to an alert touches three places: the rule, its test, and the dashboard's **Alerts** panel, whose query lists the alerts by name.
