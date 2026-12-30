import argparse
import json
import os
from itertools import batched
from uuid import uuid4

import boto3

# Batch prompts pass through SQS even when inference stays on the node.
PROMPTS = (
    "Summarise what a load balancer does in two sentences.",
    "Why does DNS cache records?",
    "What is a container image?",
    "Explain a message queue with a simple example.",
    "How does a database index speed up reads?",
    "What does an HTTP 429 response mean?",
    "Why do applications use health checks?",
    "What is horizontal scaling?",
    "How does object storage differ from a file system?",
    "Why should a worker handle duplicate messages?",
)


def messages(count, poison):
    run_id = uuid4().hex
    for i in range(count):
        job_id = f"job-{run_id}-{i + 1:04d}"
        job = {"job_id": job_id, "prompt": PROMPTS[i % len(PROMPTS)]}
        yield {"Id": job_id, "MessageBody": json.dumps(job)}

    for i in range(poison):
        yield {"Id": f"poison-{i + 1}", "MessageBody": "this is not json"}


def main():
    parser = argparse.ArgumentParser(description="Send sample jobs to the SQS batch queue.")
    parser.add_argument("--count", type=int, default=200, help="Valid jobs (default: 200)")
    parser.add_argument("--queue-url", default=os.getenv("QUEUE_URL"), help="Defaults to QUEUE_URL")
    parser.add_argument("--poison", type=int, default=0, help="Extra invalid messages (default: 0)")
    args = parser.parse_args()
    if not args.queue_url:
        parser.error("Set QUEUE_URL or pass --queue-url.")
    if args.count < 0 or args.poison < 0:
        parser.error("--count and --poison must be non-negative.")

    sqs = boto3.client("sqs", region_name=os.getenv("AWS_REGION", "us-east-1"))
    sent = 0
    # SQS accepts at most ten messages per request.
    for batch in batched(messages(args.count, args.poison), 10):
        response = sqs.send_message_batch(QueueUrl=args.queue_url, Entries=list(batch))
        sent += len(response.get("Successful", []))
        # A successful HTTP response can still contain individual failures.
        if response.get("Failed"):
            for failure in response["Failed"]:
                print(f"Failed {failure['Id']}: {failure['Code']}")
            raise SystemExit(f"Stopped after sending {sent} messages.")
    print(f"Sent {sent} messages.")


if __name__ == "__main__":
    main()
