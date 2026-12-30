# Architecture review

The demo showed that one K3s node could serve interactive requests and drain a small queue using the same local model. It did not test cloud failover, sustained capacity or recovery from node failure.

[Infrastructure diagram](architecture-detailed.png) · [Deployment guide](deployment.md)

## What happens to one batch job

The overview arrows show data flow. Workers poll SQS, KEDA reads queue depth, VictoriaMetrics scrapes LiteLLM and Grafana queries VictoriaMetrics.

```mermaid
sequenceDiagram
    participant P as Producer
    participant Q as SQS
    participant K as KEDA
    participant W as Worker
    participant L as LiteLLM
    participant O as Ollama
    participant S as S3
    participant D as Dead-letter queue
    P->>Q: Send job
    K->>Q: Read queue depth
    K->>W: Scale deployment
    W->>Q: Receive message
    Q-->>W: Body and receipt handle
    alt Valid demo job
        W->>L: Request private inference
        L->>O: Run Llama 3.2
        O-->>L: Completion
        L-->>W: Answer and usage
        W->>S: Write results/job_id.json
        S-->>W: Write succeeded
        W->>Q: Delete using receipt handle
    else Malformed demo message
        W->>Q: Request 30-second visibility timeout
        Note over Q,W: Processing failed on three receives
        Q->>D: Redrive message
    end
```

The malformed message failed JSON parsing before inference. Its three failures appear in worker logs. The LiteLLM graph measures model attempts, so it cannot establish how many jobs failed validation.

## Changes after the demo

The following changes were checked offline. The original AWS run predates them.

- [K3s bootstrap](../infra/ec2.tf) now sets the administrator kubeconfig to mode 0600. A fresh node is required to verify the bootstrap.
- [Worker configuration](../k8s/50-worker.yaml) selects private inference. The batch team script permits only that route. Test provider isolation before processing sensitive inputs.
- The [worker](../apps/worker/worker.py) renews visibility and skips inference when the result already exists. A conditional write prevents concurrent deliveries from replacing the first result. Validate slow jobs and forced termination on a live queue before relying on recovery.
- The [producer](../apps/producer/producer.py) generates a unique prefix per invocation.

## Remaining limitations

| Priority | Evidence and impact | Recommended change and verification |
| --- | --- | --- |
| Medium | The [node role](../infra/iam.tf) combines queue and bucket permissions. Pods with metadata access can share these permissions. | Separate scaler and worker permissions before admitting other workloads. Verify unrelated pods cannot read results. |
| Medium | The model, gateway, PostgreSQL and monitoring share a node and local disks. Worker scaling does not increase model capacity. | Test concurrent interactive and batch requests while measuring latency, memory and queue age. Back up state and test recovery before relying on availability. |

## Recorded outcome

Nine valid jobs produced nine files. One invalid message reached the dead-letter queue. The recorded replica transitions were 0 → 1 → 2 → 0. Four was the configured maximum. The EC2 instance remained allocated at zero workers.

For background, see [K3s cluster access](https://docs.k3s.io/cluster-access) and [SQS visibility timeouts](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html).
