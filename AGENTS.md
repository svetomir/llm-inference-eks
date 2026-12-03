# llm-inference-eks

A production-style LLM serving stack on AWS EKS (vLLM, Karpenter, KEDA, Prometheus, OpenCost), tuned for cost per 1M output tokens through measured experiments.

## Status

Weekend 1 in progress. `infra/bootstrap` is applied. `infra/cluster` passed a test session on 2026-12-03: apply, then kubectl over Tailscale to the private endpoint. `platform/` (PR on branch `platform`) bootstrapped the same day: ESO synced Argo CD's credential, and all apps reached Synced and Healthy. Still to do: the GPU smoke test (`platform/tests/`), then merge. The spot quota for G instances is pending with AWS, so GPU nodes run on-demand until it is approved.

## Layout

| Path | Holds |
| --- | --- |
| `infra/bootstrap/` | Terraform applied once by hand: GitHub OIDC provider, plan-only CI role, budget alerts, the Tailscale secret. Kept between sessions. |
| `infra/cluster/` | Terraform for VPC, EKS, Karpenter and IAM. Destroyed after every session. |
| `platform/` | Everything in the cluster, synced by Argo CD: the app of apps (`apps/`, a Helm chart with one Application per component), Karpenter NodePools, and later KEDA, kube-prometheus-stack, DCGM exporter, OpenCost. Runbook in `platform/README.md`. |
| `scripts/` | Session scripts the human runs: `bootstrap.sh` (External Secrets Operator, Argo CD and the root app, after apply) and `teardown.sh` (removes Karpenter's nodes, before destroy). |
| `serving/` | vLLM deployment values and manifests. |
| `bench/` | Load-test scripts, prompt sets and `results.csv`. |
| `docs/` | Write-up, runbook and architecture notes. |
| `.github/workflows/` | `checks.yml`: the git hooks plus a gitleaks scan on every pull request. `terraform-plan.yml`: plans each stack in its matrix and posts the plan as a pull request comment. Add new stacks to that matrix. |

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
- GPU nodes are the g6 family (NVIDIA L4), one GPU per vLLM replica. The GPU NodePool keeps hard `limits` on `cpu` and `nvidia.com/gpu`; never raise them unless asked.
- Spot first with on-demand fallback, once the spot quota is approved.

### Public repo hygiene

This repo will be public.

- No secrets, tokens, kubeconfigs, AWS account IDs or local profile names in Git. The Hugging Face token lives in AWS Secrets Manager.
- Keep the repo self-contained: no references to other organizations' internal systems.

### Benchmarks

- Change one setting per run, then rerun the same prompt set at concurrency 1, 4, 16 and 64.
- Append every run to `bench/results.csv` with its configuration, throughput, TTFT p50 and p95, and $ per 1M output tokens. Never edit past rows.
- Cost per 1M output tokens = node price per hour / output tokens per hour × 1,000,000.

### Scope

Out of scope unless asked: KServe, a service mesh, multi-GPU serving and fine-tuning. Two optional weekend 4 stretches, and nothing else from them before then:

- SGLang: the same benchmark against a second engine.
- llm-d router: its prefix-aware Endpoint Picker in standalone mode, compared with a plain Service across two vLLM replicas. Only the router; llm-d's prefill/decode disaggregation and expert parallelism need more GPUs than this project runs.

## Roadmap

1. Foundation: Terraform VPC and EKS, Karpenter NodePools, GPU drivers, ArgoCD, CI with OIDC and Checkov.
2. Serve: vLLM on one GPU, weights cached from S3, cold start measured by stage.
3. Observe: Prometheus and Grafana, DCGM, OpenCost, baseline benchmark.
4. Optimize: quantization, batching, prefix caching, chunked prefill, spot vs on-demand, KEDA autoscaling, scale to zero, and a spot-loss failure test.
5. Publish: SLOs and alerts, runbook, results in the README, write-up.
