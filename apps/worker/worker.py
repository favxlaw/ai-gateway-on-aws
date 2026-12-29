import json
import logging
import os
import signal
from datetime import UTC, datetime
from time import monotonic

import boto3
from openai import OpenAI

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
required = ("QUEUE_URL", "BUCKET", "OPENAI_BASE_URL", "OPENAI_API_KEY")
missing = [name for name in required if not os.getenv(name, "").strip()]
if missing:
    raise SystemExit("Missing environment variables: " + ", ".join(missing))

QUEUE_URL = os.environ["QUEUE_URL"]
BUCKET = os.environ["BUCKET"]
MODEL = os.getenv("MODEL", "default")
MAX_TOKENS = int(os.getenv("MAX_TOKENS", "200"))
region = os.getenv("AWS_REGION", "us-east-1")
sqs = boto3.client("sqs", region_name=region)
s3 = boto3.client("s3", region_name=region)
# Groq's free tier can return 429 above ~30 requests/min. Let the SDK
# retry with backoff before counting throttling as a failed attempt.
client = OpenAI(max_retries=5, timeout=60.0)
stopping = False


def stop(signum, frame):
    # Finish the current job before exiting on scale-down.
    global stopping
    stopping = True


def process(message):
    start = monotonic()
    receipt = message["ReceiptHandle"]
    job_id = message["MessageId"]
    try:
        job = json.loads(message["Body"])
        job_id = job["job_id"]
        response = client.chat.completions.create(
            model=MODEL,
            messages=[{"role": "user", "content": job["prompt"]}],
            max_tokens=MAX_TOKENS,
        )
        result = {
            "job_id": job_id,
            "message_id": message["MessageId"],
            "model": response.model,
            "answer": response.choices[0].message.content,
            "usage": response.usage.model_dump() if response.usage else None,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        s3.put_object(
            Bucket=BUCKET, Key=f"results/{job_id}.json",
            Body=json.dumps(result).encode(), ContentType="application/json",
        )
        sqs.delete_message(QueueUrl=QUEUE_URL, ReceiptHandle=receipt)
        logging.info("job=%s model=%s tokens=%s duration=%.2fs", job_id, response.model,
                     response.usage.total_tokens if response.usage else "unknown",
                     monotonic() - start)
    except Exception as error:
        logging.error("job=%s model=%s duration=%.2fs error=%s", job_id, MODEL,
                      monotonic() - start, error)
        # Leave the message on SQS and retry in 30 seconds instead of five minutes.
        # After three unsuccessful receives, SQS moves it to the dead-letter queue.
        try:
            sqs.change_message_visibility(
                QueueUrl=QUEUE_URL, ReceiptHandle=receipt, VisibilityTimeout=30,
            )
        except Exception as error:
            logging.error("job=%s could not shorten visibility timeout: %s", job_id, error)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while not stopping:
        batch = sqs.receive_message(
            QueueUrl=QUEUE_URL, MaxNumberOfMessages=1, WaitTimeSeconds=20,
        )
        for message in batch.get("Messages", []):
            process(message)
