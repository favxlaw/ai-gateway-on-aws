# A self-hosted AI gateway on AWS

I wanted to see how far I could get with one CPU-only EC2 instance serving two kinds of work. A person asking a question expects an answer while they wait. A script submitting a batch of prompts can wait for results, but it needs a way to tell which jobs finished and which ones failed.

I used LiteLLM to give both callers the same model API and Amazon SQS to let the batch jobs wait their turn. Both paths ran Llama 3.2 1B through Ollama on the same machine.

For the end-to-end test, I sent **nine valid prompts and one deliberately malformed message**. Nine JSON files landed in S3. The malformed message went to a dead-letter queue after three failed attempts. The worker count went from zero to two and back to zero.

![Interactive requests go through LiteLLM to Ollama. Background jobs reach the same gateway through SQS and Python workers.](docs/architecture-overview.png)

[Deployment guide](docs/deployment.md) · [Infrastructure diagram at full size](docs/architecture-detailed.png) · [Worker sequence diagram](docs/architecture-review.md)

## Two ways to ask the same question

Suppose I want a one-sentence explanation of how a load balancer works. For an interactive request, my client sends a message to LiteLLM's OpenAI-compatible `/v1/chat/completions` endpoint with a team key and the model alias `private`. LiteLLM checks the key, routes the prompt to Ollama and returns the answer over the same connection. PostgreSQL holds the team, key, budget and usage records.

For a batch, the [Python producer](apps/producer/producer.py) sends a message like this directly to SQS using AWS credentials.

```json
{
  "job_id": "example-001",
  "prompt": "Explain what a load balancer does in one sentence."
}
```

A successful send means SQS accepted the job. The answer comes later. A [worker](apps/worker/worker.py) reads the message, calls LiteLLM with its own team key and writes the answer, model, token usage, timestamp and message ID to `results/example-001.json` in S3. A caller that knows the job ID can retrieve the result without keeping an HTTP connection open.

That distinction matters when reading the overview. The OpenAI SDK handles chat requests. The batch producer uses the AWS SDK, and the worker makes the model call on its behalf.

## Where a prompt can go

I gave the same local model two aliases because they have different failure policies. If Ollama is unavailable, a request to `private` should fail locally. A request to `local-first` may send the prompt to Groq. That decision belongs to the caller, before a provider fails.

| Requested alias | First destination | If that route fails |
| --- | --- | --- |
| `private` | Ollama on EC2 | No external fallback |
| `local-first` | Ollama on EC2 | May fall back to `default` |
| `default` | Groq, GPT-OSS 120B | No additional fallback configured |
| `hard` | Google Gemini | No additional fallback configured |

The [LiteLLM configuration](k8s/30-litellm.yaml) defines all four aliases. I tested only `private`. The name `default` identifies the Groq route. The [worker deployment](k8s/50-worker.yaml) explicitly selects `private`, and the [team setup script](scripts/teams.sh) restricts the batch key to that alias.

Here, **private refers to where inference runs**. A queued prompt still passes through SQS, and the answer persists in S3. That boundary matters when deciding what data to submit.

## What runs on the instance

[OpenTofu](infra/) provisions the network, compute, queues, bucket, IAM roles and shutdown schedule. A single K3s node runs the gateway, model, database, workers and monitoring stack. I chose this layout to exercise Kubernetes scheduling and autoscaling on a small deployment where I could see the trade-offs of sharing one machine.

[![Detailed AWS architecture showing the VPC, K3s namespaces, managed queues and storage, Session Manager access and optional external model routes](docs/architecture-detailed.png)](docs/architecture-detailed.png)

The `m7i-flex.large` has two vCPUs and 8 GiB of memory. Ollama pulls the model onto a local persistent volume. PostgreSQL and the monitoring services also use storage on the node. Restarting a pod can preserve its data. Losing the node and its disk takes those local copies with it.

The [network configuration](infra/vpc.tf) places the node in a public subnet so it can download packages, images and model files. The [security group](infra/security.tf) has no inbound rules by default. I used AWS Systems Manager Session Manager to tunnel to the Kubernetes API, then forwarded individual services to my laptop. The diagram shows LiteLLM's service port, 4000. I used port 4001 on the laptop.

### What actually scales

When the queue is empty, there can be zero worker pods. KEDA checks the queue depth and starts the worker deployment when messages arrive. The [scaling policy](k8s/50-worker.yaml) targets five outstanding messages per worker, caps the deployment at four workers and allows a 60-second cooldown before returning to zero.

The ten-message run produced these replica changes.

| Transition | What happened |
| --- | --- |
| 0 → 1 | KEDA activated the deployment when work arrived. |
| 1 → 2 | The Kubernetes autoscaler increased the replica count against the queue target. |
| 2 → 0 | The queue drained and the workers shut down after the cooldown. |

**Two workers still shared one model server.** More workers can fetch more jobs concurrently, but they also compete with interactive requests for the same CPU. The next capacity test I would run is to hold the chat request rate constant, increase batch concurrency and measure both chat latency and the age of the oldest queued job.

## Why the worker writes to S3 first

If the worker deleted a message before saving its answer, a crash between those operations would lose the job. Writing to S3 first leaves a recoverable failure. If the upload succeeds and the worker dies before deleting the message, SQS can deliver it again.

I tightened that recovery path after the AWS run. The current producer generates a unique prefix for each batch. On redelivery, the worker checks for the result before calling the model. If two workers race, a conditional S3 write lets the first saved answer stand. Both workers could still spend time generating an answer. Reusing a job ID for a different prompt would also return the earlier result, so each ID must identify one immutable request.

SQS hides a received message from other consumers for five minutes. The current worker renews that window every 90 seconds during processing. If processing fails, it requests a shorter 30-second wait before retrying. The [queue policy](infra/sqs.tf) moves the message to the dead-letter queue after three unsuccessful receives.

The malformed test message failed during JSON parsing. It never reached the model. That gave me a useful check on the monitoring setup.

## Reading the dashboard alongside the queue

![Grafana during the test showing a burst of model attempts, increased P95 latency, input and output token rates and estimated spend](docs/screenshots/grafana.png)

During the burst, the one-minute request rate peaked around 22 model attempts per minute and P95 latency reached roughly nine seconds. The graph includes interactive requests as well as worker traffic. Those values describe a short run on one shared machine. They establish neither sustained throughput nor a latency guarantee.

When investigating a missing answer, I start with the job ID. The worker logs show whether it reached inference. An S3 object shows that the answer was saved. A message in the dead-letter queue shows that processing exhausted its receive attempts. A healthy model dashboard alone would have missed the malformed job entirely.

[VictoriaMetrics](k8s/40-victoriametrics.yaml) scraped LiteLLM and itself every 15 seconds. The [captured targets page](docs/screenshots/targets.png) shows both endpoints up at capture time and four earlier scrape errors for LiteLLM. The [Grafana dashboard](k8s/41-grafana.yaml) uses internal token prices for Ollama so local requests count toward team budgets. AWS bills for the underlying resources separately.

## Running it yourself

The original AWS environment has been torn down. The diagrams and screenshots above are stored in this repository. The [deployment guide](docs/deployment.md) walks through provisioning a fresh environment, checking one chat request, submitting the ten-message batch, inspecting the queues and removing the resources.

To exercise the worker without AWS credentials or a running model, use Python 3.12 or later from the repository root.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r apps/worker/requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```

The [seven tests](tests/test_batch.py) mock AWS and LiteLLM. They cover the private route, write ordering, duplicate delivery, failed uploads, malformed input, visibility renewal and unique job IDs. I verified the post-demo changes locally. The [architecture review](docs/architecture-review.md) records what still needs a live test.

## Operating limits

This is a single-node lab. The node is a shared failure point, and workloads with access to instance credentials can share the [node role's permissions](infra/iam.tf). Before hosting unrelated teams, I would separate workload identities, test database restoration and measure how interactive requests behave under sustained batch load.

Scaling to zero releases worker resources. The EC2 instance keeps running so it can serve chat requests. An [EventBridge schedule](infra/scheduler.tf) stops the instance at 22:00 UTC by default, interrupting any work still in progress. Storage can continue to incur charges while the instance is stopped.

**Save any results you need before destroying the stack.** The [bucket configuration](infra/s3.tf) allows OpenTofu to empty the bucket during teardown, and terminating the node deletes its root volume.
