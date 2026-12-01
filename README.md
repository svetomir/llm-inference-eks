# llm-inference-eks

Serving an open-weight LLM on AWS EKS with vLLM, then cutting its cost per 1M tokens with measured experiments.

> Work in progress. Results land here as each stage is measured.

## Stack

- **Serving:** vLLM, OpenAI-compatible API, one NVIDIA L4 (g6) per replica
- **Platform:** EKS, Karpenter (spot first), KEDA, ArgoCD
- **Observability:** Prometheus, Grafana, DCGM exporter, OpenCost
- **Delivery:** Terraform, GitHub Actions with OIDC, Checkov

## Layout

| Path | Holds |
| --- | --- |
| `infra/` | Terraform: a small bootstrap stack and the cluster |
| `platform/` | ArgoCD apps for the platform add-ons |
| `serving/` | vLLM deployment |
| `bench/` | Load tests and results |
| `docs/` | Write-up and runbook |

## License

[MIT](LICENSE)
