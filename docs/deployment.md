# Deploy the gateway on AWS

[Project overview](../README.md) · [Infrastructure diagram](architecture-detailed.png)

## Run local tests

Run these commands from the repository root with Python 3.12 or later. The [batch tests](../tests/test_batch.py) and [chat tests](../tests/test_chat.py) use mocks for AWS, LiteLLM and memory storage, so you can run them without credentials, a model or a live database.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r apps/worker/requirements.txt -r apps/chat/test-requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```

The tests simulate failed uploads, duplicate deliveries and visibility renewal. These recovery changes were tested locally after the AWS run. See the [architecture review](architecture-review.md) for the remaining live checks.

## AWS environment

Run the deployment commands from the repository root. Use the same AWS account, region and kubeconfig in every terminal. Set `AWS_DEFAULT_REGION=us-east-1` in your shell environment.

## Before you provision resources

Use a disposable AWS environment in `us-east-1`. The manifests assume this region. You need OpenTofu 1.10+, AWS CLI with Session Manager, kubectl, Helm, Docker, Python 3.12+, Bash, jq, curl and envsubst. AWS resources incur charges.

### Provision the node

From the repository root, review [the defaults](../infra/terraform.tfvars.example) and run

```bash
tofu -chdir=infra init
tofu -chdir=infra plan
tofu -chdir=infra apply
tofu -chdir=infra output -raw ssm_k8s_tunnel_command
```

Wait for the node to register with Systems Manager. Run the printed tunnel command in a separate terminal and leave it open. Use `tofu -chdir=infra output -raw ssm_shell_command` to open a node shell and use sudo to securely copy the contents of `/etc/rancher/k3s/k3s.yaml` into a dedicated local kubeconfig. Restrict it to your user, set `KUBECONFIG` to that file and verify the server points to `https://127.0.0.1:6443`. Keep cluster credentials and state files out of Git.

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

Keep the forward open. It maps local port 4001 to service port 4000. On that same machine, open `http://127.0.0.1:4001/ui/` in a browser and create a batch team and virtual key. Allow only the private model. Store the virtual key in the worker Secret. Alternatively, [teams.sh](../scripts/teams.sh) creates both demo teams using the exported master key `MK`. It prints credentials, so keep its output private.

### Test the gateway before adding the queue

In a second Bash terminal, enter the batch key at the hidden prompt. The request should return a short answer. If it fails, check the key permissions and confirm that `kubectl -n models exec deploy/ollama -- ollama list` includes `llama3.2:1b` before troubleshooting SQS.

```bash
read -rs -p 'Batch key: ' BATCH_KEY
echo
printf 'Authorization: Bearer %s\n' "$BATCH_KEY" |
  curl -fsS -H @- -H 'Content-Type: application/json' \
    http://127.0.0.1:4001/v1/chat/completions \
    -d '{"model":"private","messages":[{"role":"user","content":"Explain a queue in one sentence."}]}' |
  jq -er '.choices[0].message.content'
unset BATCH_KEY
```

## Streamed chat and conversation memory

The chat API is optional and stays internal to the cluster. It validates a LiteLLM team key before accessing conversation data, uses that same key for inference, streams OpenAI-compatible SSE events, and stores conversation messages in the existing PostgreSQL database. Conversation ownership is scoped to the API key digest and UUID. The API key is not written to PostgreSQL. By default, only the most recent 20 messages are sent as context and each message expires after 30 days. Use the same API key for follow-ups; a rotated key has a separate history. `GET` reads the caller’s latest messages and `DELETE` removes that caller’s conversation.

Build the image and make it available to K3s, either by pushing it to GHCR or importing it on the node as described for the worker. Then deploy the service and open a local port-forward:

```bash
export GITHUB_USER="your-lowercase-ghcr-owner"
bash scripts/build-chat.sh
docker push "ghcr.io/$GITHUB_USER/ai-gateway-chat:v1"
envsubst < k8s/60-chat.yaml | kubectl apply -f -
kubectl -n gateway rollout status deployment/chat
kubectl -n gateway port-forward svc/chat 4002:4002
```

In a second terminal, enter a LiteLLM team key allowed to use `private`. Start a conversation and keep the generated UUID for follow-up requests:

```bash
read -rs -p 'LiteLLM team key: ' CHAT_KEY
echo
CONVERSATION_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
printf 'Authorization: Bearer %s' "$CHAT_KEY" |
  curl -NfsS -H @- -H 'Content-Type: application/json' \
    "http://127.0.0.1:4002/v1/conversations/$CONVERSATION_ID/messages" \
    -d '{"content":"Explain a queue in one sentence."}'
printf '\nConversation: %s\n' "$CONVERSATION_ID"
```

`curl -N` disables client-side buffering so events appear as the model streams. Send another `POST` to the same URL with a follow-up prompt to include stored context. Check or clear the conversation with:

```bash
printf 'Authorization: Bearer %s' "$CHAT_KEY" |
  curl -fsS -H @- "http://127.0.0.1:4002/v1/conversations/$CONVERSATION_ID"
printf 'Authorization: Bearer %s' "$CHAT_KEY" |
  curl -fsS -X DELETE -H @- "http://127.0.0.1:4002/v1/conversations/$CONVERSATION_ID"
unset CHAT_KEY CONVERSATION_ID
```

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

![Grafana showing request attempts, P95 latency, token rates and estimated spending during the private demo](screenshots/grafana.png)

[VictoriaMetrics scrape targets during the demo](screenshots/targets.png)

VictoriaMetrics scrapes LiteLLM every 15 seconds. Run each forward in its own terminal.

```bash
kubectl -n monitoring port-forward svc/victoriametrics 8428:8428
kubectl -n monitoring port-forward svc/grafana 3000:3000
```

These addresses work only on the computer running the corresponding forward. Restart the forward if its pod restarts.

| Local browser address | What to look for |
| --- | --- |
| `http://127.0.0.1:8428/targets` | Both scrape targets report UP. |
| `http://127.0.0.1:3000/d/ai-gateway/ai-gateway` | Select the interval covering your test. |
| `http://127.0.0.1:8428/vmui/` | Run the query below to graph deployment attempts per minute. |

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
