# Cold start

How long vLLM takes from "scale to one replica" to the first streamed token, when no GPU node is running. It's the cost a scale-to-zero setup pays on the first request after idle (weekend 4).

**7 min 51 s**: Qwen3-8B (BF16) on vLLM v0.34.0, one g6.xlarge on-demand in us-east-1, measured 2026-12-04 by `bench/cold_start.py`. One run; the raw row is in `bench/cold_start.csv`.

| Stage | Seconds | Share | What happens |
| --- | --- | --- | --- |
| Node | 54 | 11% | Karpenter launches the instance (4 s), it boots and joins the cluster (28 s), the device plugin registers the GPU (20 s) |
| Weights | 80 | 17% | `fetch-weights` copies 15.3 GiB from S3 to local NVMe with the AWS CLI's CRT client: about 195 MB/s |
| Image | 183 | 39% | The node pulls `vllm/vllm-openai:v0.34.0`, 10.0 GB, from Docker Hub through the NAT gateway |
| Load | 133 | 28% | vLLM starts and imports (about 36 s), loads the weights onto the GPU (42 s), runs `torch.compile` (23 s), sizes the KV cache and captures CUDA graphs (about 23 s), then passes its readiness probe |
| First token | 0.8 | | The first request on the fresh server |
| Gaps | 21 | 4% | Scheduling, probe intervals and polling between stages |

The GPU node bills from launch, so each cold start costs about $0.09 of g6.xlarge time before it serves anything.

## On a node that's already running

**3 min 37 s** (`bench/cold_start.py --warm`, same node, same day): weights 77 s, image 0 s (already on the node), load 125 s, first token 0.5 s, gaps 14 s. `torch.compile` still took 22.5 s, because its cache doesn't survive the pod.

The 4 min 15 s difference is the node launch plus the image pull. That's what keeping an idle GPU node buys, for about $0.80 an hour.

## Weekend 4: AWQ weights, image from ECR

**6 min 28 s** (2026-12-06, from no GPU node): the best configuration from `docs/optimizations.md` (Qwen3-8B-AWQ with an FP8 KV cache), with the vLLM image copied once into ECR in the region (`serving/jobs/copy-image.yaml`, `serving/README.md`).

| Stage | BF16, Docker Hub (2026-12-04) | AWQ, ECR (2026-12-06) |
| --- | --- | --- |
| Node | 54 s | 49 s |
| Weights | 80 s (15.3 GiB) | 28 s (5.7 GiB) |
| Image | 183 s | 186 s |
| Load | 133 s | 106 s |
| First token | 0.8 s | 0.5 s |
| Total | 7 min 51 s | 6 min 28 s |

- **The 83 s saved all come from the smaller weights:** 52 s less to download, 27 s less to load onto the GPU.
- **ECR didn't make the pull faster.** The kubelet pulled 10.04 GB in 185 s, 54 MB/s, about as long as from Docker Hub through the NAT gateway. Two different network paths giving the same time point to the node, not the network: containerd decompresses gzip layers on one core and unpacks them one after another. That's inferred; the pull's own stages weren't timed. SGLang's 16 GB image later pulled at 58 MB/s from Docker Hub on the same node type (`docs/sglang.md`), which fits.
- **ECR still saves about $0.45 per new GPU node:** the layers come through the VPC's free S3 gateway endpoint instead of the NAT gateway, which charges $0.045 per GB. A cold start's GPU time costs about $0.09, so the NAT charge was the larger cost of each scale-up.
- **What would shorten the pull:** zstd-compressed layers, which decompress several times faster than gzip; AWS's SOCI snapshotter in its parallel-pull mode, not checked against this node image; or a node snapshot with the image already on it, which removes the pull.

## What to try in weekend 4

Biggest saving first:

1. **Image (183 s).** Serve the image from ECR in the same region (a pull-through cache): faster pulls, and no NAT gateway charge per GB. Lazy loading (SOCI) or a node snapshot with the image already pulled could cut further. Done with a one-off copy, not a pull-through cache: no faster, but no NAT charge (above).
2. **Weights and load (80 s + 42 s).** Stream the weights from S3 straight into GPU memory (vLLM's `--load-format runai_streamer`), which overlaps the two stages. On the g6.xlarge, vLLM also skipped its read-ahead because the 15.3 GiB checkpoint is larger than the 10.3 GiB of RAM the pod can use, so the GPU load ran at about 360 MB/s; a g6.2xlarge (32 GiB) would allow it.
3. **`torch.compile` (23 s).** Keep vLLM's compile cache between pods instead of rebuilding it each start.
4. **Node (54 s).** Only a node that's already running removes this, which is the scale-to-zero trade-off itself: an idle g6.xlarge costs about $0.80 an hour.

## Other findings from the same start

- **KV cache:** 2.6 GiB after 15.3 GiB of weights at `--gpu-memory-utilization 0.90`: 18,944 tokens, so 2.3 requests at the full 8,192-token context. FP8 weights (an 8.8 GiB checkpoint) would free about 6.5 GiB for KV cache.
- **Decode speed:** a single stream decodes at about 16 tokens/s (`bench/smoke_test.py`). With one request, every token reads all 16.4 GB of weights, and the L4 moves about 300 GB/s, so the ceiling is about 18 tokens/s. Batching and quantization are the levers, not GPU compute.
- **Sampling defaults:** the model's `generation_config.json` overrides vLLM's (temperature 0.6, top_p 0.95, top_k 20). Benchmarks set sampling explicitly.
