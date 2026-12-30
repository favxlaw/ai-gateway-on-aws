"""Offline batch tests. Run with the worker dependencies installed."""
import json
import os
import unittest
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError

with patch.dict(os.environ, {
    "QUEUE_URL": "https://example.invalid/jobs", "BUCKET": "demo",
    "OPENAI_API_KEY": "test", "OPENAI_BASE_URL": "http://localhost/v1",
}, clear=True), patch("boto3.client"):
    from apps.producer import producer
    from apps.worker import worker


def failure(code):
    return ClientError({"Error": {"Code": code}}, "Test")


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.services = Mock()
        for name in ("sqs", "s3", "client"):
            self.enterContext(patch.object(worker, name, getattr(self.services, name)))
        worker.s3.head_object.side_effect = failure("404")
        self.chat = worker.client.chat.completions.create
        response = self.chat.return_value
        response.model = "private"
        response.choices = [Mock(message=Mock(content="done"))]
        response.usage = None
        self.message = {
            "ReceiptHandle": "receipt", "MessageId": "message",
            "Body": json.dumps({"job_id": "demo-1", "prompt": "hello"}),
        }

    def test_unique_ids(self):
        first = list(producer.messages(2, 1))
        second = list(producer.messages(2, 0))
        self.assertEqual(len({m["Id"] for m in first[:2] + second}), 4)
        with self.assertRaises(ValueError):
            json.loads(first[-1]["MessageBody"])

    def test_private_write_before_ack(self):
        worker.process(self.message)
        self.assertEqual(self.chat.call_args.kwargs["model"], "private")
        args = worker.s3.put_object.call_args.kwargs
        self.assertEqual(args["Key"], "results/demo-1.json")
        self.assertEqual(args["IfNoneMatch"], "*")
        self.assertEqual(json.loads(args["Body"])["answer"], "done")
        self.assertEqual([c[0] for c in self.services.mock_calls][-2:],
                         ["s3.put_object", "sqs.delete_message"])

    def test_redelivery_after_failed_delete(self):
        worker.sqs.delete_message.side_effect = [RuntimeError(), None]
        worker.process(self.message)
        worker.s3.head_object.side_effect = None
        worker.process(self.message)
        self.chat.assert_called_once()
        worker.s3.put_object.assert_called_once()
        self.assertEqual(worker.sqs.delete_message.call_count, 2)

    def test_concurrent_writer(self):
        worker.s3.put_object.side_effect = failure("PreconditionFailed")
        worker.process(self.message)
        worker.sqs.delete_message.assert_called_once()

    def test_failed_upload_retries(self):
        worker.s3.put_object.side_effect = failure("AccessDenied")
        worker.process(self.message)
        worker.sqs.delete_message.assert_not_called()
        self.assertEqual(worker.sqs.change_message_visibility.call_args.kwargs["VisibilityTimeout"], 30)

    def test_bad_input_skips_inference(self):
        for body in ("invalid", '{"job_id":"../bad","prompt":"hello"}'):
            worker.process(dict(self.message, Body=body))
        self.chat.assert_not_called()
        worker.sqs.delete_message.assert_not_called()
        self.assertEqual(worker.sqs.change_message_visibility.call_count, 2)

    def test_visibility_renewal(self):
        with patch.object(worker, "Event") as event:
            event.return_value.wait.side_effect = [False, True]
            with worker.visibility_lease("receipt"):
                pass
            event.return_value.set.assert_called_once()
        worker.sqs.change_message_visibility.assert_called_once_with(
            QueueUrl=worker.QUEUE_URL, ReceiptHandle="receipt", VisibilityTimeout=300)
