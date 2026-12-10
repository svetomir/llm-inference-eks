# llm-inference-eks

A production-style LLM serving stack on AWS EKS (vLLM, Karpenter, KEDA, Prometheus, OpenCost), tuned for cost per 1M output tokens through measured experiments.

## Status

The llm-d router stretch is done (2026-12-10, branch `llm-d-router`, `docs/router.md`), so both stretches are. The llm-d router v1.1.0 runs in standalone mode, its Endpoint Picker and Envoy in one pod with no Gateway API, InferencePool or mesh (`platform/apps/templates/serving-router.yaml`, Argo CD app `serving-router`), as a second way in beside the `vllm` Service. Across two replicas on the same two nodes, with 128 prompt prefixes (`--workload multi-prefix --prefixes 128`), it fit 30% more load within the SLO than the Service at 23% less per token ($0.364 against $0.473 per 1M), and 43% at $0.332 with its prefix index sized for the text (`lruCapacityPerServer: 4096`, kept). With no shared prefix, or 8, both reached the same limit. Behind it, a replacement replica got half the traffic as soon as it was ready. Its defaults didn't fit: the affinity threshold, prefill speed, TTFT penalty and index size all come from measurements. A session holds two replicas with KEDA's `minReplicaCount: 2` on its branch (`serving/README.md`, "Router"), not the pause annotation, which Argo CD reports as Suspended, stopping the root app's sync waves.

The SGLang stretch is done (2026-12-09, branch `sglang`, `docs/sglang.md`). On the same GPU node, SGLang v1.0.0 with mixed chunked prefill (`--enable-mixed-chunk`) ties vLLM: $0.253 per 1M output tokens within the SLO at 3.45 requests/s, and GSM8K within chance. With its defaults it fell one rate step short ($0.257 at 3.39), because each arriving request's prefill ran as a step of its own and paused decoding. SGLang stays in `serving/sglang/` (Argo CD app `serving-sglang`) at 0 replicas; a comparison session swaps it onto vLLM's node (`serving/README.md`).

Weekend 5 is done (2026-12-08, PR #7). The README has the results, an architecture diagram, cost per hour and how to run it; `docs/runbook.md` covers four failures; `docs/write-up.md` tells the story from $0.94 to $0.25. SLOs (99% availability over an hour, plus the two latency limits) are Prometheus rules with unit tests in CI (`platform/monitoring/vllm-slo.yaml`, `docs/slo.md`), checked in a live session: the latency alert fired at 3.69 requests/s, and deleting both replicas spent the hour's error budget. The public-repo hygiene check passed: gitleaks found nothing in all 16 commits, no account ID or private name appears in Git or in any PR comment or its edit history, and the 13 old Terraform plan runs whose logs showed the account ID had their logs deleted. The repo went public the same day (PR #8), with a ruleset on `main`.

Weekend 4 is done (2026-12-06). The best configuration, Qwen3-8B-AWQ with an FP8 KV cache, costs $0.25 per 1M output tokens within the SLO (TTFT p95 ≤ 2 s, time per output token p50 ≤ 100 ms, under random arrivals), against BF16's $0.94: 3.7× cheaper, with no measurable loss on GSM8K (`docs/optimizations.md`). Also measured: FP8 kernels on the L4, spot pricing, prefix caching, chunked prefill (`docs/optimizations.md`); one replica vs two under node loss (`docs/failure-test.md`); the cold start with the image from ECR (`docs/cold-start.md`); KEDA, and scale to zero analysed, not run (`docs/autoscaling.md`). Weekend 5 (publish) followed.

Weekend 3 is done (2026-12-04). Prometheus, Grafana, the DCGM exporter and OpenCost run from `platform/`, and the **vLLM serving** dashboard shows latency, queue, KV cache, GPU and $ per 1M output tokens. The BF16 baseline is in `bench/results.csv` and `docs/baseline.md`: $1.07 per 1M output tokens at concurrency 16 (2 s p95 TTFT), and a KV-cache wall near 29 concurrent requests.

Weekend 2 is done (2026-12-04). vLLM serves Qwen3-8B (`serving/`), streaming works through the OpenAI client, and the first cold start took 7 min 51 s, broken down in `docs/cold-start.md`.

Weekend 1 is done (2026-12-04). `infra/bootstrap` stays applied. A session applies `infra/cluster`, runs `scripts/bootstrap.sh`, and ends with `scripts/teardown.sh` then destroy, which removed all 90 resources cleanly. kubectl reaches the private endpoint over Tailscale. A GPU pod made Karpenter launch an on-demand g6 node, and `nvidia-smi` saw the L4 (driver 580, CUDA 13.0).

AWS declined the spot quota for G instances (2026-12-04), so GPU nodes are on-demand only. Spot runs only the `cpu` NodePool (Standard spot quota: 256 vCPU); for GPUs, weekend 4 priced spot from its price history instead of running it, and the failure test terminated an on-demand instance as the stand-in for a spot interruption.

## Layout

| Path | Holds |
| --- | --- |
| `infra/bootstrap/` | Terraform applied once by hand: GitHub OIDC provider, plan-only CI role, budget alerts, the model bucket, the vLLM image repository (ECR), and empty Secrets Manager secrets (Tailscale, Argo CD's GitHub App, vLLM API key). Kept between sessions. |
| `infra/cluster/` | Terraform for VPC, EKS, the Tailscale router, and the AWS side of Karpenter, ESO and serving (IAM, Pod Identity). Destroyed after every session. |
| `platform/` | Everything in the cluster, synced by Argo CD: the app of apps (`apps/`, a Helm chart with one Application per component), Karpenter NodePools, KEDA, kube-prometheus-stack, DCGM exporter, OpenCost, the llm-d router (`templates/serving-router.yaml`, an OCI Helm chart), and the SLO rules and alerts (`monitoring/vllm-slo.yaml`, unit tests in `monitoring/tests/`). Runbook in `platform/README.md`. |
| `scripts/` | Session scripts the human runs: `bootstrap.sh` (External Secrets Operator, Argo CD and the root app, after apply) and `teardown.sh` (removes Karpenter's nodes, before destroy). |
| `serving/` | vLLM, one GPU per replica (`vllm/`, synced by Argo CD; KEDA keeps 1 to 2 replicas, `vllm/scaledobject.yaml`, so a bootstrap starts a GPU node), SGLang for the engine comparison (`sglang/`, synced by Argo CD; replicas set in Git, 0 between sessions) and one-off jobs applied by hand (`jobs/`, such as copying a model to S3 or the vLLM image to ECR). Runbook in `serving/README.md`. |
| `bench/` | Python scripts: `smoke_test.py` and `cold_start.py` (laptop, `uv run`; cold starts go to `cold_start.csv`), `load_test.py` (in the cluster via `serving/jobs/load-test.yaml` and `slo-test.yaml`, against vLLM or, with `--engine sglang`, SGLang, through the Service or the llm-d router; rows go to `results.csv` and `slo.csv`, each replica's requests and prefix-cache hits to `routing.csv`), `failure_probe.py` (in the cluster via `serving/jobs/failure-probe.yaml`; rows go to `failure.csv`), and `quality.py` (laptop; GSM8K accuracy, rows go to `quality.csv`). |
| `docs/` | Write-up, runbook and architecture notes. |
| `.github/workflows/` | `checks.yml`: the git hooks, a gitleaks scan and the alert rules' unit tests on every pull request. `terraform-plan.yml`: plans each stack in its matrix and posts the plan as a pull request comment. Add new stacks to that matrix. |

## Commands

```bash
prek install                                  # once per clone: installs the git hooks
prek run --all-files                          # fmt, tflint, checkov, gitleaks, yaml checks; required before commits
terraform -chdir=infra/cluster init -backend-config=../backend.hcl
terraform -chdir=infra/cluster plan           # plan only; applies are the human's (see Rules)
```

State lives in an existing S3 bucket, one key per stack under `llm-inference-eks/`. The bucket name contains the account ID, so it stays in the gitignored `infra/backend.hcl` (template: `infra/backend.hcl.example`).

## Rules

### Changes and applies

- The agent proposes, CI plans and checks, the human applies. Never run `terraform apply`, `destroy` or `import`, state-changing `terraform state` commands, or mutating `kubectl`, `helm`, `argocd` or `aws` commands.
- Every change reaches `main` through a pull request. A GitHub ruleset blocks direct pushes, force pushes and deletion, and requires the `pre-commit hooks`, `alert rules` and `secret scan` checks. Nobody can bypass it, the owner included. Pull requests merge by squash only.
- `.claude/hooks/guard_mutations.py` blocks those commands for Claude Code. It is a seatbelt, not a sandbox: never route around it through scripts, Makefiles or `bash -c`.
- When a change needs an apply, give the exact command for the human to run and what its plan should show.
- Cluster state comes from Git through ArgoCD. Fix drift by changing the manifest, never by hand.
- Secrets live in AWS Secrets Manager and reach the cluster only through External Secrets Operator (`platform/secrets/`). ESO's Pod Identity role in `infra/cluster/external_secrets.tf` lists each secret it may read; add a secret there before adding its ExternalSecret. Never put secret values in Git or Terraform.
- Argo CD reads this repo through a GitHub App stored in `llm-inference/argocd-github-app`.

### AWS

- Region `us-east-1`, one personal account. The provider pins it with `allowed_account_ids`, read from a gitignored `*.tfvars` file.
- Tag every resource `project=llm-inference` through the provider's `default_tags`.
- The EKS API endpoint is private. kubectl reaches it over Tailscale, through the subnet router in `infra/cluster/tailscale.tf`. Never make the endpoint public to work around a broken route.
- System nodes are Graviton (`t4g`, arm64). Anything that runs on them needs an arm64 or multi-arch image.
- GPU nodes are g6.xlarge or g6.2xlarge (one NVIDIA L4), one GPU per vLLM replica. The GPU NodePool keeps hard `limits` on `cpu` and `nvidia.com/gpu`; never raise them or widen the sizes unless asked.
- GPU nodes are on-demand only: AWS declined the G spot quota. CPU nodes use spot first, with on-demand fallback. The benchmark jobs (`serving/jobs/load-test.yaml`, `slo-test.yaml`, `failure-probe.yaml`) pin on-demand `cpu` nodes and carry `karpenter.sh/do-not-disrupt`, so neither a spot interruption nor consolidation ends a test and takes its log.

### Public repo hygiene

This repo is public.

- No secrets, tokens, kubeconfigs, AWS account IDs or local profile names in Git.
- Values that contain the account ID, such as the plan role's ARN and the state bucket's name, go in GitHub repository secrets, never variables. Actions logs of a public repo are readable by anyone, and GitHub masks only secrets.
- Keep the repo self-contained: no references to other organizations' internal systems.

### Benchmarks

- Model: Qwen3-8B in BF16 as the baseline, and Qwen's official `Qwen3-8B-FP8` and `Qwen3-8B-AWQ` for the quantization runs. Every request disables thinking (`chat_template_kwargs: {"enable_thinking": false}`).
- Record the GPU instance type and capacity type with every run; cost per token depends on them.
- Change one setting per run, then rerun the same prompt set at concurrency 1, 4, 16, 32 and 64 (32 since weekend 4; earlier runs have no 32 row). `bench/load_test.py` does this: fixed seeded prompts of ~400 tokens (394 measured), 256 output tokens each, run from inside the cluster. Keep its defaults across runs. The exceptions are the workload experiments: `--workload shared-prefix` for prefix caching (a shared ~1,000-token block before each prompt), `--workload mixed` for chunked prefill (every 10th prompt ~6,000 tokens; its extra stats go to `bench/mixed.csv`) and `--workload multi-prefix` for the router (one of `--prefixes` such blocks before each prompt, 8 by default). Label those runs `<config>@<workload>`, and `<config>@multi-prefix-<N>` for other than 8 blocks.
- Latency limit (SLO): TTFT p95 ≤ 2 s and time per output token p50 ≤ 100 ms, under random arrivals. Every configuration also runs the SLO test (`bench/load_test.py --rates`, job `serving/jobs/slo-test.yaml`): Poisson arrivals at rising rates. A rate's random sample can deliver 15% more or less than its nominal rate within the measured window, so judge on the load actually delivered, `measured / duration_s`. A configuration's result is the highest delivered load among rows that meet both, priced by that row's `usd_per_1m_output_tokens`, with the lowest delivered load that missed as the other end of its bracket. Every configuration gets the same samples (one fixed seed per rate). The concurrency sweep starts N requests at once, so its TTFT measures a burst: report it, but don't judge the SLO on it.
- Every change that alters the math (model, KV-cache dtype, linear kernel) also runs `bench/quality.py` (the first 250 GSM8K test problems, thinking off, greedy) with `--ref baseline-bf16`, and reports the answers lost and gained.
- Append every run to `bench/results.csv` with its configuration, throughput, TTFT p50 and p95, and $ per 1M output tokens. SLO tests go to `bench/slo.csv`, each level's per-replica requests and prefix-cache hits (vLLM, since the router stretch) to `bench/routing.csv`, failure tests to `bench/failure.csv` (per-request records in `bench/failure/`), cold-start runs to `bench/cold_start.csv`, quality runs to `bench/quality.csv` (per-problem results in `bench/quality/`). Never edit past rows in any of them.
- `bench/load_test.py` prices every node the engine's pods run on, summed, once at the start (`2x g6.xlarge` for two replicas; before the router stretch, only the first pod's node). KEDA can add a second replica during a run, which the price misses, so check `kubectl -n serving get hpa` before a run, and note any run that changed replicas in its write-up, as `docs/slo.md` does for the 2026-12-08 runs at 4.0 and 8.0 requests/s, priced at one node.
- vLLM's prefix cache keeps a run's prompts until it needs the room, and the same sample sends the same prompts. Give each run on the same running pods its own `--prompt-set` (job env `PROMPT_SET`): other words, same lengths and arrival times. On 2026-12-10 a rerun of the sweep on the same pods found 33 to 78% of its prompt tokens cached. A restart, which every config change causes, empties the cache.
- Compare engines (or anything close to the SLO limit) only on the same GPU node in the same session. The same configuration at the same delivered load measured a time per output token p50 of 92, 56 and 77 ms on three sessions' nodes. Even on one node, two near-identical runs differed by up to 15% at a single rate, so treat smaller differences at one rate as noise.
- Cost per 1M output tokens = node price per hour / output tokens per hour × 1,000,000.

### Scope

Out of scope unless asked: KServe, a service mesh, multi-GPU serving and fine-tuning. Two optional weekend 4 stretches, and nothing else from them before then:

- SGLang: the same benchmark against a second engine. Done (`docs/sglang.md`).
- llm-d router: its prefix-aware Endpoint Picker in standalone mode, compared with a plain Service across two vLLM replicas. Only the router; llm-d's prefill/decode disaggregation and expert parallelism need more GPUs than this project runs. Done (`docs/router.md`).

## Roadmap

1. Foundation: Terraform VPC and EKS, Karpenter NodePools, GPU drivers, ArgoCD, CI with OIDC and Checkov.
2. Serve: vLLM on one GPU, weights cached from S3, cold start measured by stage.
3. Observe: Prometheus and Grafana, DCGM, OpenCost, baseline benchmark.
4. Optimize: quantization, batching, prefix caching, chunked prefill, spot vs on-demand, KEDA autoscaling, scale to zero, and a spot-loss failure test.
5. Publish: SLOs and alerts, runbook, results in the README, write-up.
