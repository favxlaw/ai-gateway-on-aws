# Deployment architecture

[Overview](../README.md) · [Job sequence and operational limits](architecture-review.md)

The diagram follows the lab in us-east-1. Solid arrows show application data or API calls. Dashed arrows show access, control and configuration. External models were configured but were not exercised in the demo.

```mermaid
flowchart TB
    admin[Operator]
    client[OpenAI-compatible client]
    chatclient[Streaming chat client]
    producer[Python producer]
    tofu[OpenTofu]
    subgraph aws["AWS · us-east-1"]
        subgraph vpc["VPC 10.0.0.0/16 · public subnet 10.0.0.0/24"]
            igw[Internet gateway]
            subgraph node["K3s on one m7i-flex.large · 30 GB encrypted EBS"]
                api[Kubernetes API]
                subgraph gateway
                    lite[LiteLLM]
                    chat[Chat API · SSE and memory]
                    pg[(PostgreSQL)]
                    keys[Gateway Secrets]
                    keys -.-> lite
                    lite <--> pg
                    chat -->|Conversation memory| pg
                    chat -->|Streaming inference| lite
                end
                subgraph models
                    ollama[Ollama · Llama 3.2 1B]
                    cache[(Model PVC)]
                    ollama --- cache
                end
                subgraph batch
                    workers[Python workers · 0 to 4]
                    scale[ScaledObject and TriggerAuthentication]
                    key[Team key Secret]
                    key -.-> workers
                end
                subgraph keda
                    operator[KEDA operator]
                    metrics[Metrics API server]
                    operator -.-> metrics
                end
                subgraph monitoring
                    vm[VictoriaMetrics · 14 days]
                    grafana[Grafana]
                    grafana -->|Query| vm
                end
                workers -->|Private inference| lite
                lite -->|Private| ollama
                vm -->|Scrape every 15 seconds| lite
                scale -.-> operator
                operator -.->|Scale via HPA| workers
                api -.->|Port forward| lite
                api -.->|Port forward| chat
                api -.->|Port forward| grafana
            end
        end
        ssm[Session Manager]
        role[EC2 instance profile]
        timer[EventBridge Scheduler]
        queue[ai-gateway-jobs]
        dlq[ai-gateway-jobs-dlq]
        s3[(S3 · JSON results)]
        queue -->|After three failed receives| dlq
        workers -->|Poll and delete| queue
        workers -->|Save before delete| s3
        operator -.->|Queue depth| queue
        ssm -.->|Tunnel to 6443| api
        role -.-> node
        timer -.->|Stop at 22:00 UTC| node
        lite -.->|Optional outbound routes| igw
    end
    subgraph external["External APIs · untested"]
        groq[Groq]
        gemini[Gemini]
    end
    igw -.->|default or local-first fallback| groq
    igw -.->|hard| gemini
    admin -.-> ssm
    client -->|Local port 4001 via tunnel| api
    chatclient -->|Local port 4002 via tunnel| api
    producer -->|SendMessageBatch| queue
    tofu -.->|Provision| aws
```

The security group accepts no inbound connections by default. The operator uses Session Manager to reach the Kubernetes API and runs local port forwards for the services. IMDSv2 supplies instance credentials. The shared role grants SSM access and permissions for the project queue and bucket.

KEDA targets five outstanding messages per worker. The configured maximum is four. The original test reached two workers. Queue depth drives scaling independently of the Grafana dashboard.
