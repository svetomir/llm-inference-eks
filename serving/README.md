# serving

vLLM v0.34.0 serving [Qwen3-8B](https://huggingface.co/Qwen/Qwen3-8B) on one NVIDIA L4, through the OpenAI-compatible API: BF16 for the baseline, or the [FP8](https://huggingface.co/Qwen/Qwen3-8B-FP8) or [AWQ](https://huggingface.co/Qwen/Qwen3-8B-AWQ) variant named at the top of `vllm/deployment.yaml`. Argo CD syncs `vllm/` as the `serving` app.

For the engine comparison, SGLang v1.0.0 serves the same AWQ weights with the same FP8 KV cache from `sglang/`, synced as the `serving-sglang` app (see [SGLang](#sglang)).

For the router comparison, the llm-d router (llm-d-router v1.1.0) sits in front of the vLLM pods as a second way in, next to the `vllm` Service: one pod with its Endpoint Picker and Envoy, synced from `platform/apps/templates/serving-router.yaml` as the `serving-router` app (see [Router](#router)).

| Path | Holds | Applied by |
| --- | --- | --- |
| `vllm/deployment.yaml` | vLLM: one GPU, weights fetched from S3 to local NVMe at startup, `--api-key` required | Argo CD |
| `vllm/api-key.yaml` | ExternalSecret for the API key | Argo CD |
| `vllm/aws-cli-config.yaml` | Turns on the AWS CLI's parallel (CRT) transfer client for `fetch-weights` | Argo CD |
| `vllm/service.yaml` | ClusterIP service on port 8000 | Argo CD |
| `vllm/serviceaccounts.yaml` | `vllm` (reads weights) and `model-sync` (writes them), each with a Pod Identity role from `infra/cluster/serving.tf` | Argo CD |
| `vllm/scaledobject.yaml` | KEDA: 1 to 2 replicas on the requests vLLM is running | Argo CD |
| `vllm/kustomization.yaml` | Lists the above, so Argo CD can swap in the image copy in ECR | Argo CD |
| `sglang/deployment.yaml` | SGLang: the same weights, node and resources as vLLM; replicas set in Git, 0 between sessions | Argo CD |
| `sglang/service.yaml` | ClusterIP service on port 8000, like vLLM's | Argo CD |
| `jobs/sync-model.yaml` | Copies a model from Hugging Face to S3, once per model | hand |
| `jobs/copy-image.yaml` | Copies the vLLM image to ECR, once per vLLM version | hand |
| `jobs/load-test.yaml`, `jobs/slo-test.yaml` | The concurrency sweep and the SLO test (`bench/load_test.py`), against vLLM or SGLang (`ENGINE`), through the Service or the llm-d router (`TARGET`) | hand |
| `jobs/failure-probe.yaml` | One request per second while a GPU node is lost (`bench/failure_probe.py`), through the Service or the router (`TARGET`) | hand |

The deployment has 0 replicas in Git, but KEDA's ScaledObject keeps 1 to 2, so **every bootstrap starts a GPU node**. Argo CD ignores the replica count. To scale by hand, remove the ScaledObject first (see Session).

## Once per account

`infra/bootstrap` creates the model bucket and an empty `llm-inference/vllm-api-key` secret. Fill the secret with a random key:

```bash
aws secretsmanager put-secret-value \
  --secret-id llm-inference/vllm-api-key \
  --secret-string "$(openssl rand -hex 32)"
```

## Once per model

With a cluster running and bootstrapped, copy the weights to S3. The job runs on a Graviton node from the `cpu` NodePool, not on a GPU:

```bash
kubectl apply -f serving/jobs/sync-model.yaml
kubectl -n serving logs -f job/sync-qwen3-8b
```

It ends by listing the copied files; Qwen3-8B totals about 16 GiB.

## Once per vLLM version

Copy the vLLM image into the ECR repository `infra/bootstrap` created, so GPU nodes pull it in the region instead of from Docker Hub. The job runs on a `cpu` node and copies only the amd64 image (about 10 GB):

```bash
kubectl apply -f serving/jobs/copy-image.yaml
kubectl -n serving wait job/copy-vllm-image \
  --for=condition=complete --timeout=30m
kubectl -n serving logs job/copy-vllm-image | tail -2
```

Then rerun `scripts/bootstrap.sh` (with `REVISION` if you track a branch). It finds the copy and has Argo CD swap the deployment's image for it; Git keeps the Docker Hub name, because the ECR one holds the account ID. For a new vLLM version, change the tag in `vllm/deployment.yaml` and `jobs/copy-image.yaml` together.

## Session

Tools on the laptop: `brew install uv`. KEDA starts one vLLM replica as soon as the cluster is bootstrapped; watch it come up:

```bash
kubectl -n serving get pods -w
```

From zero this takes about 6.5 minutes: Karpenter launches a g6 node, `fetch-weights` copies the model to NVMe, the node pulls the vLLM image, and vLLM loads the weights onto the GPU. The pod is `1/1 Running` when it's ready.

While `vllm/scaledobject.yaml` exists, KEDA owns the replica count, between 1 and 2 on the requests vLLM is running, and undoes any manual scaling within seconds, including scaling to 0. `bench/cold_start.py` and the failure test below scale by hand, so they need the ScaledObject removed from `vllm/kustomization.yaml` first.

Then, in a second terminal, forward the port:

```bash
kubectl -n serving port-forward svc/vllm 8000:8000
```

And back in the first, the smoke test:

```bash
export VLLM_API_KEY="$(aws secretsmanager get-secret-value \
  --secret-id llm-inference/vllm-api-key \
  --query SecretString --output text)"
uv run bench/smoke_test.py
```

It streams a short answer and prints time to first token and decode speed.

Cold start, stage by stage (appends to `bench/cold_start.csv`):

```bash
uv run bench/cold_start.py          # from no GPU node
uv run bench/cold_start.py --warm   # pod restart on a running GPU node
```

The full run first scales to 0 and waits for Karpenter to remove the GPU node, which takes about 6 minutes.

Load test (`bench/load_test.py`), from inside the cluster so laptop latency stays out of the numbers. It runs concurrency 1, 4, 16, 32 and 64 with ~400-token prompts and 256 output tokens each, takes about 9 minutes, and prints one `RESULT` line per level, and for vLLM one `ROUTING` line too: the requests each replica served and how much of their prompts its prefix cache held (read from Prometheus, 30 s after each level):

```bash
kubectl -n serving create configmap load-test-script \
  --from-file=bench/load_test.py \
  --from-file=bench/failure_probe.py \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl -n serving delete job load-test --ignore-not-found
kubectl apply -f serving/jobs/load-test.yaml
kubectl -n serving wait job/load-test \
  --for=condition=complete --timeout=60m
kubectl -n serving logs job/load-test > /tmp/load-test.log
grep '^RESULT,' /tmp/load-test.log \
  | cut -d, -f2- >> bench/results.csv
grep '^ROUTING,' /tmp/load-test.log \
  | cut -d, -f2- >> bench/routing.csv
```

The block waits for the job to finish, then saves its log and appends its rows to `bench/results.csv` straight away. Don't wait longer: Karpenter can remove the job's `cpu` node a minute after the job ends (`consolidateAfter: 1m`), and the pod's logs go with it. To watch, follow the log from a second terminal, where interrupting it costs nothing:

```bash
kubectl -n serving logs -f job/load-test
```

On a node that has just joined, `logs` can fail for a few seconds (`ContainerCreating`, or `tls: internal error` before the kubelet's serving certificate is ready); run it again. If the job fails, the wait runs to its timeout: check the second terminal and stop it with Ctrl-C.

The job labels its rows `baseline-bf16`. To label a run differently, swap the value as you apply the job, in place of the `kubectl apply` line above:

```bash
sed 's/value: baseline-bf16/value: fp8/' \
  serving/jobs/load-test.yaml | kubectl apply -f -
```

SLO test, from the same ConfigMap: requests arrive at random (Poisson) at rising rates, 0.5 to 3.75 per second, and each rate's row says whether it meets the SLO in AGENTS.md. It stops once TTFT p95 passes 10 s, and takes about 3 minutes per rate. Label it the same way:

```bash
kubectl -n serving delete job slo-test --ignore-not-found
sed 's/value: baseline-bf16/value: fp8/' \
  serving/jobs/slo-test.yaml | kubectl apply -f -
kubectl -n serving wait job/slo-test \
  --for=condition=complete --timeout=60m
kubectl -n serving logs job/slo-test > /tmp/slo-test.log
grep '^SLO,' /tmp/slo-test.log \
  | cut -d, -f2- >> bench/slo.csv
grep '^ROUTING,' /tmp/slo-test.log \
  | cut -d, -f2- >> bench/routing.csv
```

Watch it with `kubectl -n serving logs -f job/slo-test` from a second terminal, as with the load test. Send vLLM nothing else while either test runs, including the quality check below: extra requests change the latencies being measured.

Both jobs take a `WORKLOAD`: `random` (the default, every baseline run), `shared-prefix`, where every prompt starts with the same ~1,000-token block, for prefix caching, `mixed`, where every 10th prompt is ~6,000 tokens, for chunked prefill, or `multi-prefix`, where each prompt starts with one of `PREFIXES` such blocks (8 by default), for the router. `mixed` also prints a `MIXED` line per level, with TTFT for short and long prompts apart and the gaps between streamed tokens; append those to `bench/mixed.csv` with `grep '^MIXED,' … | cut -d, -f2-`. The CSVs have no workload column, so label those runs `<config>@<workload>`, swapping both values as you apply:

```bash
sed -e 's/value: baseline-bf16/value: awq-kv-fp8@shared-prefix/' \
    -e 's/value: random/value: shared-prefix/' \
  serving/jobs/load-test.yaml | kubectl apply -f -
```

Quality check (`bench/quality.py`), from the laptop through the port-forward. It sends the first 250 GSM8K test problems with thinking off and greedy decoding, and scores each final answer. Each run writes `bench/quality/<config>/<timestamp>.jsonl` and appends a row to `bench/quality.csv`; `--ref` compares with an earlier config problem by problem. Don't run it during a load test:

```bash
uv run bench/quality.py --config baseline-bf16
uv run bench/quality.py --config fp8 --ref baseline-bf16
```

## SGLang

SGLang v1.0.0 serves the weights of vLLM's best configuration, Qwen3-8B-AWQ, with an FP8 KV cache (`--kv-cache-dtype fp8_e4m3`, vLLM's `fp8`), at the same 8,192-token context, on the same node with the same resources. SGLang picks the AWQ Marlin kernels and the FlashInfer attention backend on the L4 by itself. One setting differs from its defaults: `--enable-mixed-chunk` fits new requests' prefill into the decode step, as vLLM does, which brought it level with vLLM under random arrivals. The results are in `docs/sglang.md`.

Only numbers from the same GPU node compare: vLLM's time per output token (p50) at 3.45 requests/s delivered was 92, 56 and 77 ms on three sessions' nodes. A GPU node holds one replica of either engine, so a session runs vLLM first and then hands its node to SGLang:

1. On the session's branch, set the GPU NodePool's `nvidia.com/gpu` limit to 1 (`platform/karpenter/nodepool-gpu.yaml`). Karpenter then can't add a node for SGLang at the swap, so SGLang waits for vLLM's GPU; and a second vLLM replica that KEDA adds under load stays Pending, so every row prices one node.
2. Bootstrap with `REVISION=<branch>`. KEDA starts vLLM; SGLang stays at 0.
3. Run vLLM's tests, as above.
4. Swap, in one commit: pause KEDA at 0 replicas in `vllm/scaledobject.yaml`,

   ```yaml
   metadata:
     annotations:
       autoscaling.keda.sh/paused-replicas: "0"
   ```

   and set `replicas: 1` in `sglang/deployment.yaml`. Push, then have Argo CD re-read Git for both apps and watch the pods:

   ```bash
   kubectl -n argocd annotate application serving \
     argocd.argoproj.io/refresh=normal --overwrite
   kubectl -n argocd annotate application serving-sglang \
     argocd.argoproj.io/refresh=normal --overwrite
   kubectl -n serving get pods -o wide -w
   ```

   The vLLM pod terminates and SGLang's starts on the same node. The first start pulls a 16 GB image from Docker Hub (about 4 min 40 s), and SGLang then takes about 5 minutes to start, most of it capturing prefill CUDA graphs. The pod is `1/1 Running` when it's ready.

5. Check what SGLang chose by itself (the AWQ kernel, attention backend, KV cache size, CUDA graph sizes):

   ```bash
   kubectl -n serving logs deploy/sglang > /tmp/sglang-start.log
   grep -i -E 'awq|marlin|attention|kv|graph|fraction|chunk' \
     /tmp/sglang-start.log
   ```

6. Forward the port with `kubectl -n serving port-forward svc/sglang 8000:8000`; the smoke test and the quality check then work as for vLLM. Both engines use the same API key.
7. Run the jobs with the engine swapped as well as the label:

   ```bash
   sed -e 's/value: baseline-bf16/value: sglang-awq-kv-fp8/' \
       -e 's/value: vllm$/value: sglang/' \
     serving/jobs/slo-test.yaml | kubectl apply -f -
   ```

While vLLM is paused, its availability alert (`VLLMUnavailable`) fires on the dashboard; Alertmanager is off, so nothing else happens. SGLang's metrics have `sglang:` names (`sglang:num_running_reqs`, `sglang:token_usage` for the KV cache, `sglang:cache_hit_rate` for the prefix cache): query them in Grafana's Explore, since the **vLLM serving** dashboard reads `vllm:` names. Before the branch merges, remove the pause, and set SGLang back to 0 replicas and the GPU limit back to 2.

## Router

The llm-d router runs in standalone mode: one pod on a `cpu` node, with the Endpoint Picker (EPP) and Envoy, from the `llm-d-router-standalone` chart (`platform/apps/templates/serving-router.yaml`). Envoy listens on `llm-d-router-epp.serving:8081`, asks the EPP where each request should go, and sends it to that vLLM pod. The EPP finds the pods by their `app: vllm` label, so the router needs no Gateway API, InferencePool or service mesh. Both ways in reach the same pods: the `vllm` Service balances connections, the router balances requests and keeps each prompt prefix on the replica that has it cached. Its profile and the results are in `docs/router.md`.

A comparison needs both replicas up for the whole session, on the same two nodes for both ways in:

1. On the session's branch, set `minReplicaCount: 2` in `vllm/scaledobject.yaml`. With the maximum also at 2, KEDA holds two replicas from bootstrap to teardown, and can't drop one in a lull between tests. The GPU NodePool's limit of 2 already allows both. Don't use KEDA's `paused-replicas` annotation from bootstrap, as the SGLang swap does mid-session: Argo CD reports a paused ScaledObject as `Suspended`, the `serving` app with it, and the root app then never syncs the apps after it (monitoring, OpenCost, the router).
2. Bootstrap with `REVISION=<branch>`. Two GPU nodes start. Check that both vLLM pods run on different nodes, and that the EPP found them and read their cache size:

   ```bash
   kubectl -n serving get pods -o wide
   kubectl -n serving logs deploy/llm-d-router-epp -c epp \
     | grep -i -E 'endpoint|block|capacity|error' | head -20
   ```

3. Smoke test through the router, with the port forwarded to it instead of to the Service:

   ```bash
   kubectl -n serving port-forward svc/llm-d-router-epp 8000:8081
   uv run bench/smoke_test.py
   ```

4. Run every test twice, through the Service and then through the router, swapping `TARGET` as well as the label. Give every run its own `PROMPT_SET` (1, 2, 3 and so on): vLLM's prefix cache keeps each run's prompts, and the next run of the same sample would find them cached. For example, the SLO test at two replicas' rates:

   ```bash
   c=awq-kv-fp8-x2-router
   kubectl -n serving delete job slo-test --ignore-not-found
   sed -e "s/value: baseline-bf16/value: $c/" \
       -e 's/value: service$/value: router/' \
       -e 's/value: "0"$/value: "3"/' \
       -e 's/value: "0.5,0.75.*"/value: "5,6,6.5,7,7.5,8"/' \
     serving/jobs/slo-test.yaml | kubectl apply -f -
   ```

   For the multi-prefix workload, also swap `WORKLOAD`, and `PREFIXES` for other than 8 blocks:

   ```bash
   c=awq-kv-fp8-x2-service@multi-prefix-128
   sed -e "s/value: baseline-bf16/value: $c/" \
       -e 's/value: random/value: multi-prefix/' \
       -e 's/value: "8"/value: "128"/' \
       -e 's/value: "0"$/value: "6"/' \
       -e 's/value: "0.5,0.75.*"/value: "3,4,4.5,5,5.5,6,6.5"/' \
     serving/jobs/slo-test.yaml | kubectl apply -f -
   ```

   Save the log and append its `SLO` and `ROUTING` lines as above. vLLM's prefix caches and the router's record of where each prefix went carry over from one test to the next, so each multi-prefix test starts at a low rate that brings them to the workload's steady state.

5. The failure test behind the router needs no scaling (KEDA holds two replicas; the Deployment replaces the lost pod). Apply the probe with the router, both replicas and its own label, then terminate a node as in [Failure test](#failure-test):

   ```bash
   kubectl -n serving delete job failure-probe --ignore-not-found
   sed -e 's/value: awq-kv-fp8$/value: awq-kv-fp8-x2-router/' \
       -e 's/value: "1"/value: "2"/' \
       -e 's/value: service$/value: router/' \
     serving/jobs/failure-probe.yaml | kubectl apply -f -
   ```

The EPP's own metrics (`llm_d_epp_*`, scraped through the chart's ServiceMonitor) include how often the prefix filter kept a request on its cached replica and how often load made it let go. Before the branch merges, set `minReplicaCount` back to 1.

## Failure test

What a client sees when a GPU node disappears, with one replica and then two. GPU nodes are on-demand only, so a spot interruption can't be triggered; terminating the instance stands in for it, without the 2-minute warning spot would give, so it's the worst case. `bench/failure_probe.py` sends one request per second for 15 minutes through the `vllm` Service from a `cpu` node, with no retries, and records each request's outcome.

1. Set the replicas and wait until every vLLM pod is `1/1 Running` (two replicas use both GPUs the NodePool allows):

   ```bash
   kubectl -n serving scale deployment vllm --replicas=1
   kubectl -n serving get pods -l app=vllm -w
   ```

2. Start the probe, with the ConfigMap holding both scripts (the load-test block above). The job records 1 replica:

   ```bash
   kubectl -n serving delete job failure-probe --ignore-not-found
   kubectl apply -f serving/jobs/failure-probe.yaml
   kubectl -n serving logs -f job/failure-probe
   ```

3. When the probe's log says so, at about 2 minutes, terminate the instance under a vLLM pod, from a second terminal:

   ```bash
   node="$(kubectl -n serving get pod -l app=vllm \
     -o jsonpath='{.items[0].spec.nodeName}')"
   id="$(kubectl get node "$node" \
     -o jsonpath='{.spec.providerID}' | cut -d/ -f5)"
   date -u +%FT%TZ
   aws ec2 terminate-instances --instance-ids "$id"
   ```

   Watch the recovery with `kubectl -n serving get pods -l app=vllm -o wide -w` and `kubectl get nodeclaims -w`.

4. When the probe ends, save its records at once (its `cpu` node can go a minute later):

   ```bash
   kubectl -n serving wait job/failure-probe \
     --for=condition=complete --timeout=30m
   kubectl -n serving logs job/failure-probe > /tmp/failure.log
   mkdir -p bench/failure
   grep '^PROBE,' /tmp/failure.log | cut -d, -f2- \
     > "bench/failure/awq-kv-fp8-1-replica-$(date -u +%Y%m%dT%H%M%SZ).csv"
   grep '^SUMMARY,' /tmp/failure.log \
     | cut -d, -f2- >> bench/failure.csv
   ```

For two replicas, scale to 2 in step 1, name the file `…-2-replicas-…` in step 4, and in step 2 apply the job with the count swapped:

```bash
sed 's/value: "1"/value: "2"/' \
  serving/jobs/failure-probe.yaml | kubectl apply -f -
```

With the ScaledObject in Git, the way to stop GPU spending is to end the session (`scripts/teardown.sh`, then destroy). Without it, scale to 0:

```bash
kubectl -n serving scale deployment vllm --replicas=0
```

Karpenter removes the node about 5 minutes later.

## Notes

- **Thinking mode:** Qwen3 reasons in `<think>` blocks by default. Clients turn it off per request with `chat_template_kwargs: {"enable_thinking": false}`, as both scripts do.
- **Context:** `--max-model-len=8192`, which leaves room for KV cache next to about 16 GB of weights on the 24 GB L4.
- **Another model:** run the sync job with a new `MODEL` and job name, then change the S3 path in `fetch-weights` and `--model` and `--served-model-name` in `vllm/deployment.yaml`.
- **Applying a change:** Argo CD polls Git every few minutes, so a pushed change to `vllm/` (or `sglang/`, app `serving-sglang`) can sit unapplied for a while. Ask it to re-read Git right away, then check that the vLLM pod restarted before benchmarking:

  ```bash
  kubectl -n argocd annotate application serving \
    argocd.argoproj.io/refresh=normal --overwrite
  ```
