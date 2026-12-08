# platform

Everything inside the cluster, synced from Git by Argo CD. `scripts/bootstrap.sh` installs the two things that must run before Argo CD can read this private repo, then a root app that renders one Application per component:

1. **External Secrets Operator (ESO)** copies the GitHub App from Secrets Manager into Argo CD's repository credential. ESO reads Secrets Manager through its own Pod Identity role (`infra/cluster/external_secrets.tf`), so no credential passes through a laptop.
2. **Argo CD** then reads the repo with that credential.

| Path | Holds |
| --- | --- |
| `external-secrets/values.yaml` | Values for the ESO chart (installed by the bootstrap script, not synced) |
| `argocd/values.yaml` | Values for the Argo CD chart (installed by the bootstrap script, not synced) |
| `secrets/` | The ClusterSecretStore for Secrets Manager and the ExternalSecrets, starting with Argo CD's repository credential |
| `apps/` | The app of apps: a small Helm chart with one Application per component |
| `karpenter/` | EC2NodeClasses and NodePools |
| `monitoring/` | The vLLM and SGLang ServiceMonitors, the SLO rules and alerts (`vllm-slo.yaml`, unit-tested by `tests/check-rules.sh`; see `docs/slo.md`) and Grafana dashboards (`dashboards/*.json`), as a kustomization |
| `tests/` | Manifests applied by hand for checks; nothing syncs this directory |

| App | Source | Version | Sync wave |
| --- | --- | --- | --- |
| `secrets` | `platform/secrets/` in this repo | the tracked revision | 0 |
| `karpenter-crd` | `oci://public.ecr.aws/karpenter/karpenter-crd` | 1.15.3 | 0 |
| `nvidia-device-plugin` | `https://nvidia.github.io/k8s-device-plugin` | 0.20.2 | 0 |
| `karpenter` | `oci://public.ecr.aws/karpenter/karpenter` | 1.15.3 | 1 |
| `karpenter-nodepools` | `platform/karpenter/` in this repo | the tracked revision | 2 |
| `keda` | `https://kedacore.github.io/charts` | 2.21.1 | 2 |
| `serving` | `serving/vllm/` in this repo (runbook in `serving/README.md`) | the tracked revision | 3 |
| `kube-prometheus-stack` | `https://prometheus-community.github.io/helm-charts` | 94.4.2 | 3 |
| `dcgm-exporter` | `https://nvidia.github.io/dcgm-exporter/helm-charts` | 4.10.0 | 4 |
| `opencost` | `https://opencost.github.io/opencost-helm-chart` | 2.5.33 | 4 |
| `serving-sglang` | `serving/sglang/` in this repo (SGLang, for the engine comparison; 0 replicas between sessions) | the tracked revision | 4 |
| `monitoring` | `platform/monitoring/` in this repo | the tracked revision | 4 |

ESO 2.15 (chart `external-secrets` 2.15.0) and Argo CD 3.6 (chart `argo-cd` 10.20.4) run on the system nodes.

## Node pools

| NodePool | Instances | Capacity | Limits | Taint |
| --- | --- | --- | --- | --- |
| `cpu` | Graviton c, m, r, generation 7 or later | spot, then on-demand | 16 vCPU, 64 GiB | none |
| `gpu` | g6.xlarge or g6.2xlarge, 1 GPU (NVIDIA L4) | on-demand only (AWS declined the G spot quota) | 16 vCPU, 2 GPUs | `nvidia.com/gpu` |

GPU nodes run the EKS AL2023 NVIDIA AMI (driver and container toolkit); the device plugin advertises their GPUs as `nvidia.com/gpu`. Their local NVMe disks are striped (`instanceStorePolicy: RAID0`) and hold container images and emptyDir volumes, including the model weights. Both node classes pin `al2023@v20261119`.

## Once per laptop

```bash
brew install helm jq
```

## Once per GitHub App

Argo CD reads this private repo through a GitHub App with read-only Contents access, installed on this repo only. Its ID, installation ID and private key live in the Secrets Manager secret `llm-inference/argocd-github-app`, which `infra/bootstrap` creates empty and ESO copies into the cluster. Fill it from the downloaded `.pem`:

```bash
tmp="$(mktemp)"
jq -n --arg appID "<app id>" \
  --arg installationID "<installation id>" \
  --rawfile privateKey <path to .pem> \
  '{$appID, $installationID, $privateKey}' > "$tmp"
aws secretsmanager put-secret-value \
  --secret-id llm-inference/argocd-github-app \
  --secret-string "file://$tmp"
rm "$tmp"
```

Then delete the `.pem`. If the key is ever lost or leaked, generate a new one in the App's settings and store it the same way. ESO picks it up within an hour; to pick it up now:

```bash
kubectl -n argocd annotate externalsecret repo-llm-inference-eks \
  force-sync="$(date +%s)" --overwrite
```

## Once per account

The `cpu` NodePool may launch spot instances, which needs EC2's spot service-linked role. Check for it:

```bash
aws iam get-role --role-name AWSServiceRoleForEC2Spot \
  --query Role.Arn --output text
```

If that reports `NoSuchEntity`, create it once:

```bash
aws iam create-service-linked-role \
  --aws-service-name spot.amazonaws.com
```

## Session

After `terraform apply` of `infra/cluster` and `update-kubeconfig` (see `infra/cluster/README.md`):

```bash
scripts/bootstrap.sh
kubectl -n argocd get applications -w
```

To test a branch before it merges, run `REVISION=<branch> scripts/bootstrap.sh` instead.

All apps should reach `Synced` and `Healthy` within a few minutes. Then:

```bash
kubectl get nodepools,ec2nodeclasses
kubectl apply -f platform/tests/gpu-smoke-test.yaml
kubectl get nodeclaims -w
```

Karpenter launches a g6 node for the test pod, which runs `nvidia-smi` once and completes. Read its output, then delete it; Karpenter removes the empty node about 5 minutes later:

```bash
kubectl logs gpu-smoke-test
kubectl delete pod gpu-smoke-test
```

Grafana, at http://localhost:3000 (user `admin`), with the **vLLM serving** dashboard: TTFT, inter-token latency, tokens per second, queue depth, KV cache, GPU utilization, memory and power, and $ per 1M output tokens.

```bash
kubectl -n monitoring get secret grafana \
  -o jsonpath='{.data.admin-password}' | base64 -d; echo
kubectl -n monitoring port-forward svc/grafana 3000:80
```

Prometheus, Grafana, OpenCost and kube-state-metrics run on the `cpu` NodePool, so a session with monitoring adds a small Graviton node. Metrics are kept for the session only, in an `emptyDir`. Prometheus carries `karpenter.sh/do-not-disrupt`, so consolidation can't move it and lose them, as it did once mid-test (`docs/slo.md`); a spot interruption still can. Node deletion waits at most the NodePool's 5-minute `terminationGracePeriod` for it.

Argo CD's UI, at https://localhost:8080 (user `admin`):

```bash
kubectl -n argocd get secret argocd-initial-admin-secret \
  -o jsonpath='{.data.password}' | base64 -d; echo
kubectl -n argocd port-forward svc/argocd-server 8080:443
```

Before `terraform destroy`, have Karpenter remove its nodes and instance profiles:

```bash
scripts/teardown.sh
```

## Upgrading

- **AMI:** change `al2023@v<date>` in both EC2NodeClasses. Karpenter replaces nodes running the old AMI (drift).
- **Charts:** change `targetRevision` in the matching file under `apps/templates/`. Update `karpenter-crd` and `karpenter` together.
- **Argo CD and ESO:** change `argocd_chart_version` or `eso_chart_version` in `scripts/bootstrap.sh` and rerun it.
