# /// script
# requires-python = ">=3.11"
# dependencies = ["openai>=1.50"]
# ///
"""Measures vLLM's cold start, stage by stage, from zero replicas to the first token.

By default it scales serving/vllm to 0, waits until Karpenter has removed the GPU node,
then scales to 1 and times each stage. With --warm it scales back up while the GPU node
is still there, so it measures a pod start on an existing node.

Stages, in the order they happen:
  node         scale-up -> GPU node initialized; split into launch (EC2), boot (OS and
               kubelet join) and gpu (device plugin registers the GPU)
  weights      the fetch-weights init container: S3 -> local NVMe
  image        vLLM image pull
  load         vLLM container start -> ready: weights onto the GPU, CUDA graphs
  first_token  first request -> first streamed token, on the fresh server
  total        scale-up -> first token, as a client sees it; includes scheduling,
               probe and polling gaps that the stages above leave out

Appends a row to bench/cold_start.csv. Needs kubectl pointed at the cluster and
VLLM_API_KEY set (serving/README.md). From the repo root:

    uv run bench/cold_start.py
"""

import argparse
import csv
import json
import os
import re
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from openai import OpenAI

NAMESPACE = "serving"
DEPLOYMENT = "vllm"
POD_SELECTOR = "app=vllm"
GPU_NODECLAIMS = "karpenter.sh/nodepool=gpu"
LOCAL_PORT = 18000
CSV_PATH = Path(__file__).with_name("cold_start.csv")
FIELDS = [
    "timestamp_utc", "model", "image", "instance_type", "capacity_type", "warm_node",
    "node_s", "node_launch_s", "node_boot_s", "node_gpu_s",
    "weights_s", "image_s", "load_s", "first_token_s", "total_s",
]


def kubectl(*args: str) -> str:
    result = subprocess.run(["kubectl", *args], capture_output=True, text=True)
    if result.returncode != 0:
        sys.exit(f"kubectl {' '.join(args)} failed:\n{result.stderr}")
    return result.stdout


def kget(*args: str) -> dict:
    return json.loads(kubectl("get", *args, "-o", "json"))


def ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def now() -> datetime:
    return datetime.now(timezone.utc)


def seconds(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return round((end - start).total_seconds(), 1)


def wait_for(what: str, check, timeout_s: int, interval_s: float = 5):
    print(f"waiting for {what}...", flush=True)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(interval_s)
    sys.exit(f"timed out after {timeout_s}s waiting for {what}")


def condition_time(obj: dict, kind: str) -> datetime | None:
    for cond in obj.get("status", {}).get("conditions", []):
        if cond["type"] == kind and cond["status"] == "True":
            return ts(cond["lastTransitionTime"])
    return None


def vllm_pods() -> list[dict]:
    return kget("pods", "-n", NAMESPACE, "-l", POD_SELECTOR)["items"]


def gpu_nodeclaims() -> list[dict]:
    return kget("nodeclaims", "-l", GPU_NODECLAIMS)["items"]


def ready_pod() -> dict | None:
    return next((p for p in vllm_pods() if condition_time(p, "Ready")), None)


def scale(replicas: int) -> None:
    kubectl("scale", "deployment", DEPLOYMENT, "-n", NAMESPACE, f"--replicas={replicas}")


def port_open(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def first_token_seconds(api_key: str, model: str) -> tuple[float, datetime]:
    """Sends one streaming request through a port-forward; returns (TTFT, arrival time)."""
    forward = subprocess.Popen(
        ["kubectl", "port-forward", "-n", NAMESPACE, f"svc/{DEPLOYMENT}", f"{LOCAL_PORT}:8000"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for("the port-forward", lambda: port_open(LOCAL_PORT), timeout_s=30, interval_s=0.5)
        client = OpenAI(base_url=f"http://127.0.0.1:{LOCAL_PORT}/v1", api_key=api_key)
        sent = time.perf_counter()
        stream = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Say hello."}],
            stream=True,
            max_tokens=16,
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )
        for chunk in stream:
            if chunk.choices and chunk.choices[0].delta.content:
                return round(time.perf_counter() - sent, 3), now()
        sys.exit("the stream ended without a token")
    finally:
        forward.terminate()


def public_image(image: str) -> str:
    """The image as written to the CSV, which goes into Git: an ECR registry name holds
    the account ID, so keep only that it came from ECR, and the region."""
    return re.sub(r"^\d{12}\.dkr\.ecr\.([a-z0-9-]+)\.amazonaws\.com/", r"ecr.\1/", image)


def image_pull_seconds(pod_name: str, image: str) -> float:
    events = kget(
        "events", "-n", NAMESPACE, "--field-selector", f"involvedObject.name={pod_name}"
    )["items"]

    def when(event: dict, field: str) -> datetime:
        return ts(event.get(field) or event.get("eventTime") or event["metadata"]["creationTimestamp"])

    pulling = [e for e in events if e["reason"] == "Pulling" and image in e.get("message", "")]
    pulled = [e for e in events if e["reason"] == "Pulled" and image in e.get("message", "")]
    if not pulling or not pulled:
        return 0.0  # the image was already on the node
    return seconds(when(pulling[0], "firstTimestamp"), when(pulled[-1], "lastTimestamp"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--warm", action="store_true", help="keep the GPU node; time a pod start only")
    parser.add_argument("--model", help="served model name; default: the deployment's --served-model-name")
    args = parser.parse_args()

    api_key = os.environ.get("VLLM_API_KEY")
    if not api_key:
        print("Set VLLM_API_KEY first (serving/README.md).", file=sys.stderr)
        return 1

    deployment = kget("deployment", DEPLOYMENT, "-n", NAMESPACE)
    container = next(c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "vllm")
    image = container["image"]
    # Read from the spec rather than asked of vLLM, so no extra request lands in the timing.
    if args.model is None:
        names = [a.split("=", 1)[1] for a in container.get("args", []) if a.startswith("--served-model-name=")]
        if not names:
            sys.exit("no --served-model-name= in the vllm container's args; pass --model")
        args.model = names[0]

    print("scaling vLLM to 0")
    scale(0)
    wait_for("vLLM pods to exit", lambda: not vllm_pods(), timeout_s=300)
    if not args.warm:
        wait_for(
            "Karpenter to remove the GPU node (it waits 5 minutes after the node empties)",
            lambda: not gpu_nodeclaims(),
            timeout_s=1200,
            interval_s=15,
        )

    scaled_at = now()
    print(f"scaling vLLM to 1 at {scaled_at:%H:%M:%S} UTC")
    scale(1)
    pod = wait_for("vLLM to become ready", ready_pod, timeout_s=1800, interval_s=5)
    ttft, first_token_at = first_token_seconds(api_key, args.model)

    pod = kget("pod", pod["metadata"]["name"], "-n", NAMESPACE)
    node_name = pod["spec"]["nodeName"]
    node_labels = kget("node", node_name)["metadata"]["labels"]
    claim = next((c for c in gpu_nodeclaims() if c.get("status", {}).get("nodeName") == node_name), None)
    claim_created = ts(claim["metadata"]["creationTimestamp"]) if claim else None
    warm_node = claim_created is None or claim_created < scaled_at

    node = {"node_s": None, "node_launch_s": None, "node_boot_s": None, "node_gpu_s": None}
    if not warm_node:
        launched = condition_time(claim, "Launched")
        registered = condition_time(claim, "Registered")
        initialized = condition_time(claim, "Initialized")
        node = {
            "node_s": seconds(scaled_at, initialized),
            "node_launch_s": seconds(claim_created, launched),
            "node_boot_s": seconds(launched, registered),
            "node_gpu_s": seconds(registered, initialized),
        }

    init = next(s for s in pod["status"]["initContainerStatuses"] if s["name"] == "fetch-weights")
    init_done = init["state"].get("terminated") or init.get("lastState", {}).get("terminated", {})
    main_state = next(s for s in pod["status"]["containerStatuses"] if s["name"] == "vllm")["state"]
    vllm_started = ts(main_state["running"]["startedAt"]) if "running" in main_state else None

    row = {
        "timestamp_utc": f"{scaled_at:%Y-%m-%dT%H:%M:%SZ}",
        "model": args.model,
        "image": public_image(image),
        "instance_type": node_labels.get("node.kubernetes.io/instance-type"),
        "capacity_type": node_labels.get("karpenter.sh/capacity-type"),
        "warm_node": warm_node,
        **node,
        "weights_s": seconds(
            ts(init_done["startedAt"]) if init_done else None,
            ts(init_done["finishedAt"]) if init_done else None,
        ),
        "image_s": image_pull_seconds(pod["metadata"]["name"], image),
        "load_s": seconds(vllm_started, condition_time(pod, "Ready")),
        "first_token_s": ttft,
        "total_s": seconds(scaled_at, first_token_at),
    }

    print()
    for field in FIELDS[6:]:
        value = row[field]
        print(f"  {field:<14} {'-' if value is None else value:>8}")
    print(f"  on {row['instance_type']} ({row['capacity_type']}), warm node: {warm_node}")

    new_file = not CSV_PATH.exists()
    with CSV_PATH.open("a", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        if new_file:
            writer.writeheader()
        writer.writerow(row)
    print(f"\nappended to {CSV_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
