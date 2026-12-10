# llm-inference-eks

A production-style LLM serving stack on AWS EKS: vLLM on NVIDIA L4 GPUs, with Karpenter, KEDA, Argo CD, Prometheus and OpenCost. It is tuned for cost per 1M output tokens through measured experiments.

**$0.94 → $0.25 per 1M output tokens within the SLO, 3.7× cheaper, with no measurable loss on GSM8K.** Qwen3-8B on one L4 went from BF16 weights to AWQ 4-bit weights with an FP8 KV cache, and the load it serves within the SLO went from 0.93 to 3.45 requests/s. The SLO is TTFT p95 ≤ 2 s and time per output token p50 ≤ 100 ms, under random arrivals. The story is in [`docs/write-up.md`](docs/write-up.md).

## Results

One vLLM v0.34.0 replica on a g6.xlarge (one NVIDIA L4, on-demand, $0.8048 an hour), us-east-1. Each run changes one setting from the baseline or from an earlier run: the weights, the kernel, or the KV cache's data type. Its result is the highest load it served within the SLO, measured with random (Poisson) arrivals at rising rates.

| Configuration | Change | Highest load within the SLO | TTFT p95 / time per token p50 at that load | $ per 1M output tokens | GSM8K |
| --- | --- | --- | --- | --- | --- |
| `awq-kv-fp8` | AWQ 4-bit weights plus an FP8 KV cache | 3.45 requests/s | 727 ms / 92 ms | **0.25** | 94.8% |
| `awq` | AWQ 4-bit weights (16-bit math) | 2.44 requests/s | 500 ms / 49 ms | 0.36 | 94.8% |
| `fp8-triton` | FP8 weights, FP8 math (Triton kernel) | 2.38 requests/s | 484 ms / 74 ms | 0.37 | 94.4% |
| `fp8` | FP8 weights, BF16 math (vLLM's default kernel on the L4) | 1.99 requests/s | 663 ms / 68 ms | 0.44 | 92.0% (2 runs) |
| `baseline-bf16` | Qwen3-8B in BF16, vLLM defaults | 0.93 requests/s | 440 ms / 84 ms | 0.94 | 93.8% (2 runs) |

- **Cost per token follows the load served.** Every request generates 256 tokens, so at a given load every configuration costs the same per token. What the optimizations change is how much load fits within the SLO.
- **The gain is a bracket.** Each limit lies between the highest load that passed and the lowest that missed, which puts the gain between 2.7× and 4.0×.
- **GSM8K** is the first 250 test problems, thinking off, greedy. No quantized configuration differs from BF16 by more than chance (McNemar's exact test).
- Raw rows: `bench/slo.csv` (SLO test), `bench/results.csv` (concurrency sweep), `bench/quality.csv` (GSM8K). Method and per-configuration detail: [`docs/optimizations.md`](docs/optimizations.md).

Also measured on the best configuration:

| Experiment | Result | Write-up |
| --- | --- | --- |
| Prefix caching, with a shared ~1,000-token system prompt | 2.6× the load within the SLO, $0.36 against $0.94 per 1M output tokens without caching | [`optimizations.md`](docs/optimizations.md#prefix-caching-shared-prefix-workload) |
| Chunked prefill, with every 10th prompt ~6,000 tokens | The chunk limit sets how long streams stall: 0.2 s at 512 tokens, 0.7 s at the default 2,048, 2 s at 8,192 | [`optimizations.md`](docs/optimizations.md#chunked-prefill-mixed-workload) |
| Spot pricing (priced from 30 days of history, not run) | $0.16 to $0.23 per 1M output tokens, depending on the zone, in an instance type AWS reclaims often | [`optimizations.md`](docs/optimizations.md#spot-vs-on-demand-awq-kv-fp8-priced-not-run) |
| Losing the GPU node | One replica: 6 min 21 s without service, 386 of 900 requests failed. Two replicas: only the 3 requests in flight failed | [`failure-test.md`](docs/failure-test.md) |
| Cold start, from no GPU node to the first token | 6 min 28 s; pulling the 10 GB vLLM image is about half of it | [`cold-start.md`](docs/cold-start.md) |
| KEDA scale-out under a burst | KEDA added a replica within a minute, but AWS had no g6 capacity for 7.5 minutes; the replica was ready after the burst ended. On a second try AWS had capacity, and two replicas carried 7.86 requests/s | [`autoscaling.md`](docs/autoscaling.md) |
| SLO alerts on a live cluster | The latency alert fired at 3.69 requests/s; deleting both replicas left none ready for 2 min 14 s, which spent the hour's error budget and fired the availability alerts | [`slo.md`](docs/slo.md#on-a-live-cluster) |
| SGLang v1.0 instead of vLLM, on the same node | With one flag changed (mixed chunked prefill), the same limit and cost as vLLM: 3.45 requests/s and $0.25, with GSM8K within chance. With its defaults, one rate step lower ($0.257). It starts about 4.5 minutes slower from no GPU node | [`sglang.md`](docs/sglang.md) |
| Scale to zero (analysed, not run) | Saves money only on idle spells longer than about 12 minutes, and the first request then waits 6 to 14 minutes | [`autoscaling.md`](docs/autoscaling.md#scale-to-zero-analysed-not-run) |
| The llm-d router against a plain Service, two replicas on the same two nodes | With 128 prompt prefixes, too many for one replica's cache: 30% more load within the SLO at 23% less per token ($0.364 against $0.473 per 1M); 43% and $0.332 with its prefix index sized for the text. With no shared prefix, or 8, the same limit and a lower TTFT p95. A replacement replica gets traffic as soon as it's ready | [`router.md`](docs/router.md) |

## Architecture

```mermaid
flowchart LR
  laptop["Laptop<br/>terraform apply, kubectl"]
  github["GitHub<br/>this repo, Actions"]

  subgraph aws["AWS us-east-1"]
    subgraph kept["infra/bootstrap: kept between sessions"]
      s3[("S3<br/>model weights")]
      ecr[("ECR<br/>vLLM image")]
      secrets[("Secrets Manager")]
      ci["Plan-only CI role"]
    end
    subgraph cluster["infra/cluster: VPC and EKS with a private API, one per session"]
      router["Tailscale<br/>subnet router"]
      subgraph system["System nodes: 2 × t4g.large"]
        argocd["Argo CD"]
        eso["External Secrets"]
        karpenter["Karpenter"]
        keda["KEDA"]
      end
      subgraph cpu["cpu NodePool: Graviton, spot first"]
        prom["Prometheus, Grafana"]
        opencost["OpenCost"]
        bench["Benchmark jobs"]
        llmd["llm-d router<br/>Envoy, Endpoint Picker"]
      end
      subgraph gpu["gpu NodePool: g6, on-demand, one L4 per replica"]
        vllm["vLLM<br/>Qwen3-8B-AWQ, FP8 KV cache"]
        dcgm["DCGM exporter"]
      end
    end
  end

  laptop -- "Tailscale" --> router
  github -- "OIDC: terraform plan" --> ci
  github -- "platform/, serving/" --> argocd
  secrets --> eso
  karpenter -- "launches GPU nodes" --> gpu
  keda -- "1 to 2 replicas" --> vllm
  s3 -- "weights, via the S3 endpoint" --> vllm
  ecr -- "image" --> vllm
  bench -- "OpenAI API, via the Service" --> vllm
  bench -. "or via the router" .-> llmd
  llmd -- "each request, by prefix and load" --> vllm
  vllm -- "TTFT, tokens, KV cache" --> prom
  dcgm -- "GPU" --> prom
  opencost -- "$ per hour" --> prom
  prom -- "requests running" --> keda
```

- **Delivery.** Terraform builds the AWS side; CI plans every pull request through a read-only role, and a human applies. Argo CD syncs everything inside the cluster from Git: Karpenter's NodePools, KEDA, the monitoring stack and vLLM. Secrets reach the cluster only through External Secrets, from Secrets Manager.
- **Serving.** KEDA keeps one or two vLLM replicas, scaling on the requests they run; Karpenter launches a g6 node for each. At start, an init container copies the weights from S3 to the node's NVMe, through the VPC's S3 endpoint rather than the NAT gateway. Clients reach vLLM through its Service, which balances connections, or through the llm-d router, which picks a replica for each request by prompt prefix and load. The EKS API has no public endpoint: kubectl reaches it over Tailscale.
- **Cost.** OpenCost supplies the GPU node's price per hour and vLLM the tokens it generates, so the **vLLM serving** Grafana dashboard prices every token as it's served: node price per hour / output tokens per hour × 1,000,000.

![The vLLM serving Grafana dashboard after the SLO alert test: availability 92%, the error budget spent, and three alerts fired](docs/images/slo-error-budget.jpg)

The dashboard after the SLO alert test: the latency alert fired under load, then deleting both vLLM pods spent the hour's error budget ([`docs/slo.md`](docs/slo.md)).

## What it costs to run

About **$1.15 an hour** with one vLLM replica, at us-east-1 list prices (checked 2026-12-08). KEDA starts the first replica as soon as the cluster is bootstrapped, so a session pays this from bootstrap to destroy.

| Item | $ per hour |
| --- | --- |
| GPU node: g6.xlarge on-demand, one per vLLM replica | 0.805 |
| System nodes: 2 × t4g.large | 0.134 |
| EKS control plane | 0.10 |
| Graviton spot node for monitoring and benchmark jobs (Karpenter picks the size; an m7g.large was $0.048) | about 0.05 |
| NAT gateway and its public IPv4 address, plus $0.045 per GB through it | 0.05 |
| Tailscale subnet router: t4g.micro | 0.008 |
| **Total, one replica** | **about 1.15** |

A second replica adds $0.805 an hour. The $ per 1M output tokens figures count the GPU node only; the rest, about $0.34 an hour, is the platform around it. Benchmark jobs run on an on-demand Graviton node, so a spot interruption can't end a test: about $0.10 an hour more than spot while a job runs. Between sessions only `infra/bootstrap` stays: about 30 GiB of weights in S3, the 10 GB image in ECR and three secrets, about $3 a month.

## How to run it

You need an AWS account with on-demand quota for G instances (8 vCPU for two g6.xlarge, 16 for two g6.2xlarge), an S3 bucket for Terraform state, a Tailscale account, and a GitHub App that can read your copy of this repo. Tools: Terraform, the AWS CLI, kubectl, Helm, jq, uv, prek and Tailscale.

The repository is named in `platform/apps/values.yaml`, `platform/secrets/argocd-repo.yaml`, `scripts/bootstrap.sh`, `infra/bootstrap/variables.tf` and the alerts' runbook links in `platform/monitoring/vllm-slo.yaml`; change it there to run from a fork.

**Once per account:**

1. Apply `infra/bootstrap` ([`infra/bootstrap/README.md`](infra/bootstrap/README.md)): CI's OIDC role, budget alerts, the model bucket, the ECR repository and empty secrets.
2. Fill the secrets: Tailscale ([`infra/cluster/README.md`](infra/cluster/README.md)), the GitHub App ([`platform/README.md`](platform/README.md)) and the vLLM API key ([`serving/README.md`](serving/README.md)).
3. In the first session, copy the model weights to S3 and the vLLM image to ECR ([`serving/README.md`](serving/README.md), "Once per model" and "Once per vLLM version").

**Each session**, from the repository root:

```bash
terraform -chdir=infra/cluster init \
  -backend-config=../backend.hcl
terraform -chdir=infra/cluster plan -out=tfplan
terraform -chdir=infra/cluster apply tfplan
aws eks update-kubeconfig --region us-east-1 \
  --name llm-inference --alias llm-inference
scripts/bootstrap.sh
kubectl -n serving get pods -w
```

The apply takes about 15 minutes. After the bootstrap, Argo CD syncs the platform, and the first vLLM replica is ready once its cold start ends, about 6.5 minutes from the GPU node's launch. The smoke test, benchmarks, failure test and quality check are in [`serving/README.md`](serving/README.md); Grafana and Argo CD in [`platform/README.md`](platform/README.md).

**End every session** by removing what Karpenter created, then destroying the cluster:

```bash
scripts/teardown.sh
terraform -chdir=infra/cluster destroy
```

The SLOs and their alerts are in [`docs/slo.md`](docs/slo.md). When something goes wrong (a GPU pod stuck pending, the KV cache full, a slow cold start, a lost GPU node), see [`docs/runbook.md`](docs/runbook.md).

## How it's built

Changes are written with an AI coding agent (Claude Code) under one rule: the agent proposes, CI plans and checks, a human applies. The agent never runs `terraform apply`, `destroy` or mutating `kubectl`, `helm`, `aws` or `argocd` commands; a hook (`.claude/hooks/guard_mutations.py`) blocks them as a seatbelt. Every pull request runs formatting, tflint, Checkov, gitleaks and YAML checks plus the alert rules' unit tests, and gets its Terraform plan as a comment. A ruleset on `main` requires a pull request and those checks for every change, with no bypass: [#9](https://github.com/svetomir/llm-inference-eks/pull/9) adds a public S3 bucket, and Checkov blocks its merge. The agent's working rules are in [`AGENTS.md`](AGENTS.md).

## Layout

| Path | Holds |
| --- | --- |
| `infra/bootstrap/` | Terraform applied once: GitHub OIDC, the plan-only CI role, budgets, the model bucket, the ECR repository, empty secrets |
| `infra/cluster/` | Terraform per session: VPC, private EKS, the Tailscale router, IAM for Karpenter, External Secrets and serving |
| `platform/` | Everything in the cluster, synced by Argo CD: NodePools, KEDA, monitoring, SLO alerts, dashboards, OpenCost, the llm-d router |
| `serving/` | vLLM (`vllm/`, synced by Argo CD) and one-off jobs applied by hand (`jobs/`): model sync, image copy, benchmarks |
| `bench/` | Benchmark scripts and every result, as CSV |
| `docs/` | Write-ups and the runbook |
| `scripts/` | `bootstrap.sh` and `teardown.sh`, run at the start and end of a session |

## Docs

- [`docs/write-up.md`](docs/write-up.md): the project in one read, from the $0.94 baseline to $0.25
- [`docs/baseline.md`](docs/baseline.md): BF16 baseline, and why the KV cache sets its limit
- [`docs/optimizations.md`](docs/optimizations.md): quantization, KV cache, prefix caching, chunked prefill, spot pricing
- [`docs/failure-test.md`](docs/failure-test.md): losing a GPU node with one replica and with two
- [`docs/cold-start.md`](docs/cold-start.md): from no GPU node to the first token, stage by stage
- [`docs/autoscaling.md`](docs/autoscaling.md): KEDA under a burst, and scale to zero
- [`docs/slo.md`](docs/slo.md): the SLOs, the error budget and the alerts
- [`docs/sglang.md`](docs/sglang.md): SGLang against vLLM on the same node
- [`docs/router.md`](docs/router.md): the llm-d router against a plain Service, across two replicas
- [`docs/runbook.md`](docs/runbook.md): what to do when it breaks

## Not covered

Spot GPUs were priced, not run: AWS declined this account's spot quota for G instances. Out of scope: KServe, a service mesh, multi-GPU serving (including llm-d's prefill/decode disaggregation) and fine-tuning.

## License

[MIT](LICENSE)
