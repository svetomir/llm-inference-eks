# bootstrap

The long-lived stack, applied once by hand and kept when the cluster is destroyed:

- **GitHub OIDC provider**, so GitHub Actions gets short-lived AWS credentials instead of stored keys
- **`llm-inference-eks-ci-plan` role**: read-only access to the account, plus writes to this project's state lock files. CI can plan but never apply.
- **Monthly cost budget** for the whole account: emails at $50, $100 and $200 of actual spend, and when the forecast passes $200
- **`llm-inference/tailscale-oauth` secret**: the Tailscale OAuth client secret for the cluster's subnet router. Terraform creates the secret, never its value; set the value as in `infra/cluster/README.md`.
- **`llm-inference/argocd-github-app` secret**: the GitHub App Argo CD reads this repo with. Same rule; set the value as in `platform/README.md`.
- **`llm-inference/vllm-api-key` secret**: the key vLLM requires on every request. Same rule; set the value as in `serving/README.md`.
- **Model bucket** (`models.tf`): weights copied once from Hugging Face, so cluster sessions never download them again. Private, TLS only, SSE-S3.
- **vLLM image repository** (`ecr.tf`): `vllm/vllm-openai`, copied once from Docker Hub by `serving/jobs/copy-image.yaml`, so GPU nodes pull it in the region. Immutable tags, scanned on push, the two newest images kept (about $2 a month).

State lives in an existing S3 bucket under `llm-inference-eks/bootstrap/`.

## Apply

```bash
cp infra/backend.hcl.example infra/backend.hcl                              # fill in the bucket
cp infra/bootstrap/terraform.tfvars.example infra/bootstrap/terraform.tfvars  # fill in the values
terraform -chdir=infra/bootstrap init -backend-config=../backend.hcl
terraform -chdir=infra/bootstrap plan -out=tfplan
terraform -chdir=infra/bootstrap apply tfplan
```

Then store the `ci_plan_role_arn` output as the `AWS_PLAN_ROLE_ARN` secret of the GitHub repo, and the state bucket's name as the `TF_STATE_BUCKET` secret. Both contain the account ID: GitHub masks secrets in workflow logs, but not variables.
