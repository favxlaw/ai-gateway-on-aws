# AI Gateway on AWS

Run Llama 3.2 on a single EC2 instance and share it between interactive clients and background jobs. LiteLLM provides an OpenAI-compatible API. For batch work, clients submit prompts to Amazon SQS and retrieve answers from S3.

In a ten-message test, **all nine valid prompts produced JSON results**. The malformed message reached the dead-letter queue after three failed attempts. KEDA scaled the worker deployment from zero to two replicas and back to zero.

![Direct clients and SQS workers share LiteLLM and Ollama on K3s. KEDA scales workers, S3 stores results, and VictoriaMetrics feeds Grafana.](docs/ai-gateway.png)

[Detailed architecture](docs/architecture.md) · [Batch sequence diagram and architecture review](docs/architecture-review.md) · [Editable architecture diagram](docs/ai-gateway.svg)

## How a job moves through the system

1. The [producer](apps/producer/producer.py) sends a job ID and a prompt to SQS. KEDA monitors queue depth and targets five outstanding messages per worker, up to four replicas.
2. A [worker](apps/worker/worker.py) polls SQS and calls LiteLLM with a team key. PostgreSQL stores gateway keys, teams and usage records.
3. The worker writes the answer, model, usage, message ID and timestamp to `results/<job_id>.json` in S3. It deletes the SQS message only after the write succeeds.
4. On failure, the worker requests a 30-second visibility timeout. After three unsuccessful receives, SQS moves the message to the dead-letter queue.

After the demo, the producer gained unique run IDs. The worker now checks for an existing result before inference, renews visibility every 90 seconds and conditionally creates the S3 object. Concurrent deliveries can still run inference twice. Each job ID must identify one immutable request.

## Model routes

| LiteLLM alias | Destination | Test coverage |
| --- | --- | --- |
| `private` | Ollama, Llama 3.2 1B, no cloud fallback | Direct and queued requests verified |
| `local-first` | Ollama with fallback to Groq | Configured, untested |
| `default` | Groq | Configured, untested |
| `hard` | Gemini | Configured, untested |

**The worker uses `private` by default.** The original demo explicitly selected this route. The batch team created by the current script permits only this model. Inference stays on the EC2 node. SQS and S3 still handle batch data in AWS.

## Run the offline tests

Use Python 3.12 or later. These tests mock AWS and model calls. The changes described above were tested locally after teardown.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r apps/worker/requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```

## Reproduce the demo

Use a disposable AWS environment in `us-east-1`. The manifests assume this region. You need OpenTofu 1.10+, AWS CLI with Session Manager, kubectl, Helm, Docker, Python 3.12+, Bash, jq, curl and envsubst. AWS resources incur charges.

### Provision the node

From the repository root, review [the defaults](infra/terraform.tfvars.example) and run

```bash
tofu -chdir=infra init
tofu -chdir=infra plan
tofu -chdir=infra apply
tofu -chdir=infra output -raw ssm_k8s_tunnel_command
```

Run the printed tunnel command in a separate terminal. Use the `ssm_shell_command` output to open a node shell and use sudo to securely copy the contents of `/etc/rancher/k3s/k3s.yaml` into a dedicated local kubeconfig. Restrict it to your user, set `KUBECONFIG` to that file and verify the server points to `https://127.0.0.1:6443`. Keep cluster credentials and state files out of Git.

### Configure the cluster

```bash
kubectl get nodes
kubectl apply -f k8s/00-namespaces.yaml
helm repo add kedacore https://kedacore.github.io/charts
helm repo update
helm upgrade --install keda kedacore/keda -n keda --create-namespace --wait
```

Create these Kubernetes Secrets using your preferred secret manager. Generate unique passwords and a LiteLLM master key starting with `sk-`.

| Namespace | Secret | Required keys |
| --- | --- | --- |
| gateway | postgres | `POSTGRES_PASSWORD` |
| gateway | litellm | `LITELLM_MASTER_KEY`, `DATABASE_URL` |
| monitoring | grafana | `GF_SECURITY_ADMIN_PASSWORD` |
| batch | worker | `OPENAI_API_KEY` from the batch team, created below |

Use `postgresql://litellm:<URL-encoded-password>@postgres:5432/litellm` for the database URL. Add `GROQ_API_KEY` and `GEMINI_API_KEY` to the LiteLLM Secret only if using those providers.

```bash
kubectl apply -f k8s/10-ollama.yaml -f k8s/20-postgres.yaml
kubectl -n models rollout status deployment/ollama
kubectl -n models exec deploy/ollama -- ollama pull llama3.2:1b
kubectl -n gateway rollout status statefulset/postgres
kubectl apply -f k8s/30-litellm.yaml -f k8s/40-victoriametrics.yaml -f k8s/41-grafana.yaml
kubectl -n gateway rollout status deployment/litellm
kubectl -n gateway port-forward svc/litellm 4001:4000
```

Keep the forward open. In another terminal, create a batch team and virtual key through the [LiteLLM UI](http://127.0.0.1:4001/ui/). Allow only the private model. Store the virtual key in the worker Secret. Alternatively, [teams.sh](scripts/teams.sh) creates both demo teams using the exported master key `MK`. It prints credentials, so keep its output private.

### Start the batch pipeline

Set `GITHUB_USER` to your lowercase registry owner. Build the image and make it available to K3s. The demo imported the image directly on the node. Alternatively, push it to GHCR and configure pull credentials for a private package.

```bash
export GITHUB_USER="your-lowercase-ghcr-owner"
bash scripts/build-worker.sh
# If using GHCR, authenticate first and ensure K3s has pull access.
docker push "ghcr.io/$GITHUB_USER/ai-gateway-worker:v1"

export QUEUE_URL="$(tofu -chdir=infra output -raw jobs_queue_url)"
export BUCKET="$(tofu -chdir=infra output -raw bucket_name)"
envsubst < k8s/50-worker.yaml | kubectl apply -f -
kubectl -n batch get scaledobject
kubectl -n batch get deployment worker -o json | jq '.spec.template.spec.containers[0].env[] | select(.name=="MODEL")'
```

Confirm the scaler is ready and the model is `private`. Watch scaling in another terminal with `kubectl -n batch get pods -w`. Use AWS credentials with SQS send permissions for the producer.

```bash
python3.12 -m venv /tmp/ai-gateway-venv
/tmp/ai-gateway-venv/bin/pip install -r apps/producer/requirements.txt
/tmp/ai-gateway-venv/bin/python apps/producer/producer.py --count 9 --poison 1
```

### Check the outcome

```bash
kubectl -n batch get events --sort-by=.lastTimestamp | grep ScalingReplicaSet
aws s3 ls "s3://$BUCKET/results/"
aws sqs get-queue-attributes --queue-url "$(tofu -chdir=infra output -raw jobs_dlq_url)" \
  --attribute-names ApproximateNumberOfMessages
```

Allow time for retries and the 60-second scaling cooldown. The original test used unique article job IDs. With the sample producer, look for `job-<run-id>-0001.json` through `job-<run-id>-0009.json`.

## Observe the gateway

![Grafana showing request attempts, P95 latency, token rates and estimated spending during the private demo](docs/screenshots/grafana.png)

[VictoriaMetrics scrape targets during the demo](docs/screenshots/targets.png)

VictoriaMetrics scrapes LiteLLM every 15 seconds. Run each forward in its own terminal.

```bash
kubectl -n monitoring port-forward svc/victoriametrics 8428:8428
kubectl -n monitoring port-forward svc/grafana 3000:3000
```

Check [scrape health](http://127.0.0.1:8428/targets), then open the [AI Gateway dashboard](http://127.0.0.1:3000/d/ai-gateway/ai-gateway). In [VMUI](http://127.0.0.1:8428/vmui/), graph deployment attempts per minute during the run.

```promql
sum(rate(litellm_deployment_total_requests_total{job="litellm"}[1m])) * 60
```

The graph includes interactive traffic and retries. Use S3 results to count completed jobs. Dashboard spend includes internal prices assigned to Ollama for budget testing and does not measure the AWS bill.

## Operating limits and cleanup

The cluster uses one node, local persistent volumes and a shared instance role. Keep it isolated from untrusted workloads. Scaling workers to zero leaves the EC2 node running. The default nightly schedule stops it at 22:00 UTC. Storage charges can continue while stopped.

**Export results before teardown.** The bucket permits forced deletion. Destroying this stack also removes queues and the node disk containing PostgreSQL, model files and monitoring history.

```bash
tofu -chdir=infra plan -destroy
tofu -chdir=infra destroy
tofu -chdir=infra state list
```
