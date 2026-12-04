# serving

vLLM v0.34.0 serving [Qwen3-8B](https://huggingface.co/Qwen/Qwen3-8B) (BF16) on one NVIDIA L4, through the OpenAI-compatible API. Argo CD syncs `vllm/` as the `serving` app.

| Path | Holds | Applied by |
| --- | --- | --- |
| `vllm/deployment.yaml` | vLLM: one GPU, weights fetched from S3 to local NVMe at startup, `--api-key` required | Argo CD |
| `vllm/api-key.yaml` | ExternalSecret for the API key | Argo CD |
| `vllm/aws-cli-config.yaml` | Turns on the AWS CLI's parallel (CRT) transfer client for `fetch-weights` | Argo CD |
| `vllm/service.yaml` | ClusterIP service on port 8000 | Argo CD |
| `vllm/serviceaccounts.yaml` | `vllm` (reads weights) and `model-sync` (writes them), each with a Pod Identity role from `infra/cluster/serving.tf` | Argo CD |
| `jobs/sync-model.yaml` | Copies a model from Hugging Face to S3, once per model | hand |

The deployment has **0 replicas in Git**, so a bootstrap never starts a GPU node by itself. Scale it up by hand; Argo CD ignores the replica count.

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

## Session

Tools on the laptop: `brew install uv`. Start vLLM:

```bash
kubectl -n serving scale deployment vllm --replicas=1
kubectl -n serving get pods -w
```

From zero this takes several minutes: Karpenter launches a g6 node, `fetch-weights` copies the model to NVMe, the node pulls the vLLM image, and vLLM loads the weights onto the GPU. The pod is `1/1 Running` when it's ready.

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

Load test (`bench/load_test.py`), from inside the cluster so laptop latency stays out of the numbers. It runs concurrency 1, 4, 16 and 64 with ~400-token prompts and 256 output tokens each, takes about 6 minutes, and prints one `RESULT` line per level:

```bash
kubectl -n serving create configmap load-test-script \
  --from-file=bench/load_test.py \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl -n serving delete job load-test --ignore-not-found
kubectl apply -f serving/jobs/load-test.yaml
kubectl -n serving logs -f job/load-test
```

Append its rows to `bench/results.csv`:

```bash
kubectl -n serving logs job/load-test \
  | grep '^RESULT,' | cut -d, -f2- >> bench/results.csv
```

Change `CONFIG` in `jobs/load-test.yaml` to label a run (for example `fp8`) before applying it.

Stop GPU spending without destroying the cluster:

```bash
kubectl -n serving scale deployment vllm --replicas=0
```

Karpenter removes the node about 5 minutes later.

## Notes

- **Thinking mode:** Qwen3 reasons in `<think>` blocks by default. Clients turn it off per request with `chat_template_kwargs: {"enable_thinking": false}`, as both scripts do.
- **Context:** `--max-model-len=8192`, which leaves room for KV cache next to about 16 GB of weights on the 24 GB L4.
- **Another model:** run the sync job with a new `MODEL` and job name, then change the S3 path in `fetch-weights` and `--model` and `--served-model-name` in `vllm/deployment.yaml`.
