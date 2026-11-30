import json

import boto3
import pytest
from moto import mock_aws

from pipeline.handlers import ingest_handler, summary_handler, validate

GOOD = {"order_id": 1, "amount": 12.5, "currency": "bdt", "category": "Books", "ts": "2026-11-30T10:00:00+06:00"}


@pytest.fixture
def aws(monkeypatch):
    with mock_aws():
        for k, v in {"AWS_DEFAULT_REGION": "us-east-1", "AWS_ACCESS_KEY_ID": "t", "AWS_SECRET_ACCESS_KEY": "t",
                     "CURATED_BUCKET": "cur", "QUARANTINE_BUCKET": "quar", "IDEMPOTENCY_TABLE": "idem"}.items():
            monkeypatch.setenv(k, v)
        monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
        s3 = boto3.client("s3")
        for b in ("raw", "cur", "quar"):
            s3.create_bucket(Bucket=b)
        boto3.client("dynamodb").create_table(
            TableName="idem", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "object_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "object_id", "AttributeType": "S"}])
        yield s3


def event(key, etag="abc"):
    return {"Records": [{"s3": {"bucket": {"name": "raw"}, "object": {"key": key, "eTag": etag}}}]}


def test_validate_normalises_and_converts_to_utc():
    rec, err = validate(GOOD)
    assert err is None
    assert rec == {"order_id": 1, "amount_minor": 1250, "currency": "BDT", "category": "books",
                   "ts": "2026-11-30T04:00:00+00:00", "date": "2026-11-30"}


@pytest.mark.parametrize("patch,reason", [
    ({"amount": -1}, "amount must be > 0"),
    ({"currency": "XYZ"}, "unknown currency XYZ"),
    ({"category": "toys"}, "unknown category toys"),
    ({"ts": "2026-11-30T10:00:00"}, "timestamp without timezone"),
    ({"order_id": "abc"}, "malformed"),
])
def test_validate_rejects(patch, reason):
    rec, err = validate({**GOOD, **patch})
    assert rec is None and err.startswith(reason)


def test_ingest_splits_good_and_bad_and_is_idempotent(aws):
    lines = [json.dumps(GOOD), json.dumps({**GOOD, "order_id": 2, "amount": 0}), "{not json", ""]
    aws.put_object(Bucket="raw", Key="incoming/a.jsonl", Body="\n".join(lines).encode())
    first = ingest_handler(event("incoming/a.jsonl"))
    assert first == {"objects": 1, "skipped_duplicates": 0, "valid": 1, "invalid": 2}
    cur = aws.get_object(Bucket="cur", Key="orders/date=2026-11-30/a.jsonl")["Body"].read().decode()
    assert json.loads(cur)["amount_minor"] == 1250
    bad = [json.loads(x) for x in aws.get_object(Bucket="quar", Key="orders/a.jsonl")["Body"].read().splitlines()]
    assert {b["line"] for b in bad} == {2, 3}
    again = ingest_handler(event("incoming/a.jsonl"))          # S3 delivers at least once
    assert again["skipped_duplicates"] == 1 and again["valid"] == 0


def test_new_version_of_same_key_is_processed(aws):
    aws.put_object(Bucket="raw", Key="incoming/a.jsonl", Body=json.dumps(GOOD).encode())
    ingest_handler(event("incoming/a.jsonl", etag="v1"))
    assert ingest_handler(event("incoming/a.jsonl", etag="v2"))["objects"] == 1


def test_summary_counts_each_order_once(aws):
    aws.put_object(Bucket="raw", Key="incoming/a.jsonl", Body=json.dumps(GOOD).encode())
    aws.put_object(Bucket="raw", Key="incoming/b.jsonl",
                   Body="\n".join([json.dumps(GOOD), json.dumps({**GOOD, "order_id": 9, "currency": "USD"})]).encode())
    ingest_handler(event("incoming/a.jsonl"))
    ingest_handler(event("incoming/b.jsonl"))
    s = summary_handler({"detail": {"date": "2026-11-30"}})
    assert s["orders"] == 2                                     # order 1 appeared in both files
    stored = json.loads(aws.get_object(Bucket="cur", Key="summary/date=2026-11-30/summary.json")["Body"].read())
    assert stored == s
