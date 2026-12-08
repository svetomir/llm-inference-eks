#!/usr/bin/env bash
# Checks the vLLM SLO rules offline: promtool's syntax check, then the unit tests in
# vllm-slo.test.yaml. promtool reads plain rule files, so the PrometheusRule's .spec is
# extracted first. Needs promtool and yq (brew install prometheus yq). CI runs it too
# (.github/workflows/checks.yml).
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

yq '.spec' "$here/../vllm-slo.yaml" > "$tmp/vllm-slo.rules.yaml"
cp "$here/vllm-slo.test.yaml" "$tmp/"

promtool check rules "$tmp/vllm-slo.rules.yaml"
promtool test rules "$tmp/vllm-slo.test.yaml"
