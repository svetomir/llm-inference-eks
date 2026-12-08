# Runbook

What to do when vLLM misbehaves, for the four failures this project has met or measured. Each section gives what normal looks like, how to confirm the cause, and the fix. The numbers are for the best configuration (`awq-kv-fp8`: Qwen3-8B-AWQ with an FP8 KV cache) on g6 nodes in us-east-1, from the write-ups in `docs/`.

Configuration lives in Git: Argo CD reverts changes made by hand, so every fix that changes a setting goes through a pull request. Commands assume kubectl reaches the cluster over Tailscale (`infra/cluster/README.md`). The alerts in [`slo.md`](slo.md) link to these sections.

| What you see | Alert | Likely cause | Section |
| --- | --- | --- | --- |
| The vLLM pod is `Pending` for more than 2 minutes | `VLLMPodUnschedulable` (after 5 minutes) | No GPU node: AWS capacity, quota or the NodePool's limit | [GPU pod stuck pending](#gpu-pod-stuck-pending) |
| TTFT in seconds while time per output token is normal, and requests waiting | `VLLMKVCacheFull`, `VLLMTTFTHigh` | KV cache full | [Requests waiting for cache](#requests-waiting-for-cache) |
| Time per output token above 100 ms, nothing waiting | `VLLMTimePerOutputTokenHigh` | At capacity: each decode step is too slow | [At capacity, with room in the cache](#at-capacity-with-room-in-the-cache) |
| The vLLM container restarts while starting (`CrashLoopBackOff`, `OOMKilled`) | `VLLMPodNotReady` (after 10 minutes) | Out of GPU or host memory | [Out of memory at startup](#out-of-memory-at-startup) |
| A new replica takes more than 8 minutes from launch to `1/1 Running` | `VLLMPodNotReady` (after 10 minutes) | Slow cold start | [Slow cold start](#slow-cold-start) |
| Connections refused or streams cut off, and a GPU node gone | `VLLMUnavailable`, `VLLMErrorBudgetExhausted` | Lost GPU node | [Losing a GPU node](#losing-a-gpu-node) |

First look, whatever the symptom:

```bash
kubectl -n serving get pods -l app=vllm -o wide
kubectl get nodeclaims
kubectl -n serving get events \
  --sort-by=.lastTimestamp | tail -20
```

Then the **vLLM serving** dashboard in Grafana (`platform/README.md`): time to first token, inter-token latency, queue depth and KV cache usage.

## GPU pod stuck pending

**Normal:** Karpenter launches a g6 node within seconds of the pod appearing, and the node joins with its GPU advertised about 50 seconds later. The pod is `Pending` for about a minute, then `Init` while it fetches the weights.

**Check, in order:**

1. **Is Karpenter launching a node?** A NodeClaim newer than the pod means yes. If it has stayed un-`Ready` for minutes, read why:

   ```bash
   kubectl get nodeclaims -o wide
   kubectl -n kube-system logs deploy/karpenter --since=20m \
     | grep -iE 'insufficient|limit|quota|launch'
   ```

2. **No capacity in AWS.** `InsufficientInstanceCapacity` or `InsufficientCapacityError` means AWS has no on-demand g6 to sell in that zone right now. On 2026-12-06 the first two launches failed this way, and the third succeeded 7.5 minutes after the first, in us-east-1d ([`autoscaling.md`](autoscaling.md)). Karpenter retries other sizes and zones by itself: the NodePool allows g6.xlarge and g6.2xlarge in three zones.
3. **The NodePool's limit.** `exceed limits for nodepool: "gpu"` means both allowed GPUs are in use: two vLLM replicas already, or a node that hasn't gone yet. Check what the pool holds:

   ```bash
   kubectl get nodepool gpu \
     -o jsonpath='{.status.resources}'; echo
   kubectl get nodes -l pool=gpu
   ```

4. **The account's quota.** `VcpuLimitExceeded` means the account's quota for on-demand G instances (vCPU) is used up. Check it:

   ```bash
   aws service-quotas get-service-quota \
     --service-code ec2 --quota-code L-DB2E81BA \
     --query Quota.Value
   ```

5. **The node is up, but has no GPU.** If a g6 node is `Ready` and the pod still waits on `Insufficient nvidia.com/gpu`, the NVIDIA device plugin hasn't registered the GPU:

   ```bash
   cols='NAME:.metadata.name'
   cols="$cols,GPU:.status.allocatable.nvidia\.com/gpu"
   kubectl get nodes -l pool=gpu -o "custom-columns=$cols"
   kubectl -n nvidia-device-plugin get pods -o wide
   ```

**Fix:**

- **No capacity:** wait; Karpenter keeps trying. Nothing in this project removes the risk: GPU nodes are on-demand only, and on-demand capacity isn't guaranteed. AWS sells guaranteed capacity as On-Demand Capacity Reservations, billed whether used or not; they aren't set up here. If you need a GPU at a fixed time, start the session early.
- **Limit:** find what holds the GPUs. A third replica can't fit by design: the limits (16 vCPU, 2 GPUs) are this project's spending cap, and the sizes are pinned so that a shortage leaves the pod pending instead of buying a g6.4xlarge at 1.6 times the price. Change them only on purpose, in `platform/karpenter/nodepool-gpu.yaml`.
- **Quota:** request more in Service Quotas (*Running On-Demand G and VT instances*); increases can take days.
- **No GPU on the node:** check the device plugin's pod on that node and its Argo CD app (`nvidia-device-plugin`). The node's AMI ships the driver; the plugin only advertises the GPU.

## KV cache full or out of memory

vLLM keeps every running request's keys and values in the KV cache, in GPU memory next to the weights. When it's full, new requests wait. A different problem looks similar near capacity: the cache has room, but each decode step is too slow. And at startup, the cache is what usually fails to fit.

**Normal:** the KV cache size, in tokens, for each configuration, and roughly how many requests of 650 tokens (the benchmark's 394 prompt + 256 output) fit:

| Configuration | KV cache | Requests that fit |
| --- | --- | --- |
| `baseline-bf16` | 18,944 tokens (2.6 GiB) | about 29 |
| `fp8` | 64,512 tokens | about 99 |
| `awq` | 88,064 tokens | about 135 |
| `awq-kv-fp8` | 165,888 tokens | about 255 |

vLLM logs its own figures at startup:

```bash
kubectl -n serving logs deploy/vllm -c vllm \
  | grep -iE 'kv cache|concurrency'
```

### Requests waiting for cache

**Symptom:** TTFT jumps to seconds or tens of seconds, while time per output token stays normal. On the dashboard, **Queue depth** shows requests waiting and **KV cache usage** sits near 100%. The BF16 baseline did this past about 29 requests in flight: at 1.29 requests/s its TTFT p95 was 8 s while time per output token was 89 ms ([`baseline.md`](baseline.md)).

**Confirm** in Prometheus or Grafana's Explore:

```promql
max(vllm:kv_cache_usage_perc)
sum(vllm:num_requests_waiting)
sum(rate(vllm:num_preemptions_total[5m]))
```

Preemptions mean vLLM evicted running requests to make room, and will recompute them.

**Fix.** Each is a new configuration: rerun the SLO test, and for the first two, which change the math, the quality check too (`AGENTS.md`, "Benchmarks").

- **Smaller weights** leave more memory for the cache: FP8 weights gave 3.4 times BF16's cache, AWQ 4.6 times ([`optimizations.md`](optimizations.md)).
- **An FP8 KV cache** (`--kv-cache-dtype=fp8`) stores twice the tokens in the same memory: 1.9 times AWQ's cache, with no measurable loss on GSM8K.
- **More cache memory:** `--kv-cache-memory` sets the cache's size directly. vLLM's startup log said 4.48 GiB would fill the GPU for BF16, against the 2.6 GiB it took at `--gpu-memory-utilization=0.90`. Back off if the next start runs out of memory.
- **A second replica** doubles the cache, at $0.80 an hour more.

### At capacity, with room in the cache

**Symptom:** time per output token p50 above 100 ms while nothing waits and the cache is far from full. Every quantized configuration fails this way: `awq` at 2.44 requests/s ran about 31 requests, under a fifth of its cache. The server has run out of decode speed, not memory, so a larger cache won't help ([`optimizations.md`](optimizations.md)).

**Fix:** a second replica, or a faster configuration. One `awq-kv-fp8` replica stays within the SLO up to about 3.45 requests/s.

### Out of memory at startup

**Symptom:** the vLLM container restarts while starting, and the pod never becomes `1/1`.

```bash
kubectl -n serving get pods -l app=vllm \
  -o jsonpath='{..lastState.terminated.reason}'; echo
kubectl -n serving logs deploy/vllm -c vllm --previous \
  | grep -iE 'out of memory|cache blocks|max seq len'
```

- **GPU memory** (vLLM's own error): the weights plus the cache asked for don't fit. Typical causes are a `--kv-cache-memory` or `--gpu-memory-utilization` set too high, or a `--max-model-len` (8,192 here) longer than the cache can hold for one request. Lower the setting in `serving/vllm/deployment.yaml`.
- **Host memory** (`OOMKilled`): the container hit its memory limit (14 GiB for vLLM; 8 GiB for `fetch-weights`, whose parallel download was killed at 2 GiB). Raise the limit only within what the node has: a g6.xlarge has 16 GiB, a g6.2xlarge 32 GiB.

## Slow cold start

**Normal:** 6 min 28 s from no GPU node to the first token, measured 2026-12-06 with the image from ECR ([`cold-start.md`](cold-start.md)):

| Stage | Normal | Where it shows |
| --- | --- | --- |
| Node: launch, boot, GPU advertised | 49 s | the NodeClaim's age when it turns `Ready` |
| Weights: `fetch-weights` copies 5.7 GiB from S3 to NVMe | 28 s | the init container's start and end |
| Image: the node pulls the 10 GB vLLM image | 186 s | the pod's `Pulled` event: "in …s" |
| Load: weights onto the GPU, `torch.compile`, CUDA graphs | 106 s | vLLM's log, until the startup probe passes |

On a node that already has the image, a restart took 3 min 37 s with the larger BF16 weights. When AWS lacked g6 capacity, the node stage alone took 7.5 minutes, and the whole start about 13.

**Check** where the time went:

```bash
kubectl -n serving describe pod -l app=vllm \
  | sed -n '/^Events:/,$p'
kubectl -n serving get pod -l app=vllm -o \
  jsonpath='{..initContainerStatuses[0].state}'; echo
kubectl -n serving logs deploy/vllm -c vllm \
  | grep -iE 'took|takes|finished in'
```

For a full stage-by-stage measurement, run `bench/cold_start.py` (`serving/README.md`; it needs KEDA's ScaledObject removed first).

**Fix, by stage:**

- **Node:** see [GPU pod stuck pending](#gpu-pod-stuck-pending).
- **Weights:** `fetch-weights` restarting means it ran out of memory (`OOMKilled`; it needs about 8 GiB). Weights that come slowly may be going through the NAT gateway instead of the VPC's S3 endpoint, which also costs $0.045 per GB: check that the private route tables still list the endpoint (`infra/cluster/vpc.tf`).
- **Image:** check where it comes from. A `docker.io` image means `scripts/bootstrap.sh` found no copy in ECR: run the copy job (`serving/README.md`, "Once per vLLM version") and rerun the bootstrap. Docker Hub also limits anonymous pulls per IP, and every node pulls through the one NAT address.

  ```bash
  kubectl -n serving get deploy vllm \
    -o jsonpath='{..containers[0].image}'; echo
  ```

  From ECR, about 3 minutes is normal: the time goes to decompressing and unpacking the layers, not the network. Shortening it needs zstd layers, a lazy-loading snapshotter (SOCI) or a node image with vLLM already pulled; none is set up here.
- **Load:** `torch.compile` takes about 23 s on every start, because its cache doesn't survive the pod. The startup probe allows 15 minutes; past that, the kubelet restarts the container, and its log says which step it reached.

Every start pays the node and the image again unless a GPU node is already running. Keeping one costs $0.80 an hour, which is the trade-off behind keeping KEDA's minimum at one replica ([`autoscaling.md`](autoscaling.md#scale-to-zero-analysed-not-run)).

## Losing a GPU node

A spot interruption, a hardware failure or a terminated instance all end the same way: the node and its vLLM replica are gone. GPU nodes here are on-demand only, so the failure test terminated an instance, the worst case: a spot interruption would give 2 minutes of warning ([`failure-test.md`](failure-test.md)).

**Normal:** Karpenter's interruption handling learns of the termination from EC2's events, through its SQS queue, and removes the node within seconds: 2 s in the test. A replacement pod is created at once, and is ready after a cold start, about 6.5 minutes.

| | One replica | Two replicas |
| --- | --- | --- |
| Requests failed in the test | 386 of 900 (42.9%) | 3 of 900 (0.33%) |
| What clients see | Streams in flight stall until their timeout; then every connection is refused for 6 min 21 s | The lost replica's streams are cut off; the survivor serves everything else |

**Check:**

```bash
kubectl get nodeclaims -w
kubectl -n serving get pods -l app=vllm -o wide -w
kubectl -n serving get endpointslices \
  -l kubernetes.io/service-name=vllm -o wide
```

If the dead node is still listed a minute after the instance went, the interruption handling isn't working. Check that Karpenter logs no errors reading its queue (`llm-inference-karpenter`). Without it, Kubernetes marks the node `NotReady`, then waits 5 more minutes by default before replacing its pod.

**Fix:**

- **One replica:** nothing to do but wait for the replacement. If its node can't launch, see [GPU pod stuck pending](#gpu-pod-stuck-pending).
- **Two replicas:** the survivor carries the load as long as it's within one replica's capacity, about 3.45 requests/s. Clients lose only their in-flight requests; retries belong in the client or a gateway in front of vLLM.
- **Afterwards, check that the replacement gets traffic.** In the test it got none: the Service balances connections, not requests, and the client kept its connections to the survivor open. Compare requests per pod:

  ```promql
  sum by (pod) (rate(vllm:request_success_total[5m]))
  ```

  A replica at zero while the other serves everything needs clients that open new connections, or a layer-7 router in front of vLLM.
- **To survive the next loss:** keep two replicas (`minReplicaCount: 2` in `serving/vllm/scaledobject.yaml`, $0.80 an hour more). Scaling up after the loss is too slow to help: a new replica takes 6 to 14 minutes.
