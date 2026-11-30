"""Lambda handlers for the serverless order pipeline.

ingest_handler   S3 ObjectCreated on raw/*.jsonl -> validate each record ->
                 curated/date=YYYY-MM-DD/<file>.jsonl  +  quarantine/<file>.jsonl (with reasons).
                 Idempotent per (object key, ETag) through a DynamoDB claim.
summary_handler  EventBridge schedule -> aggregate one curated day -> curated/summary/date=.../summary.json
"""
from __future__ import annotations

import json
import os
import time
import urllib.parse
from collections import defaultdict
from datetime import UTC, datetime, timedelta

import boto3

CURRENCIES = {"BDT", "USD", "EUR", "INR"}
CATEGORIES = {"electronics", "fashion", "grocery", "books", "home"}
CLAIM_TTL_S = 15 * 60


def _clients():
    kw = {"endpoint_url": os.environ["AWS_ENDPOINT_URL"]} if os.environ.get("AWS_ENDPOINT_URL") else {}
    return boto3.client("s3", **kw), boto3.client("dynamodb", **kw)


def validate(rec: dict) -> tuple[dict | None, str | None]:
    """Return (normalised record, None) or (None, reason)."""
    try:
        oid = int(rec["order_id"])
        amount = float(rec["amount"])
        cur = str(rec["currency"]).upper()
        cat = str(rec["category"]).lower()
        ts = datetime.fromisoformat(str(rec["ts"]).replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError) as exc:
        return None, f"malformed: {type(exc).__name__}: {exc}"
    if amount <= 0:
        return None, "amount must be > 0"
    if cur not in CURRENCIES:
        return None, f"unknown currency {cur}"
    if cat not in CATEGORIES:
        return None, f"unknown category {cat}"
    if ts.tzinfo is None:
        return None, "timestamp without timezone"
    ts = ts.astimezone(UTC)
    return {"order_id": oid, "amount_minor": round(amount * 100), "currency": cur, "category": cat,
            "ts": ts.isoformat(), "date": ts.date().isoformat()}, None


def _claim(ddb, table: str, key: str, etag: str) -> bool:
    """Claim an object for processing. False if it is already done or being processed."""
    now = int(time.time())
    try:
        ddb.put_item(
            TableName=table,
            Item={"object_id": {"S": f"{key}#{etag}"}, "status": {"S": "IN_PROGRESS"},
                  "expires_at": {"N": str(now + CLAIM_TTL_S)}},
            # New object, or a previous attempt that died and whose claim has expired.
            ConditionExpression="attribute_not_exists(object_id) OR (#s = :p AND expires_at < :now)",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":p": {"S": "IN_PROGRESS"}, ":now": {"N": str(now)}})
        return True
    except ddb.exceptions.ConditionalCheckFailedException:
        return False


def ingest_handler(event: dict, context=None) -> dict:
    s3, ddb = _clients()
    table = os.environ["IDEMPOTENCY_TABLE"]
    curated, quarantine = os.environ["CURATED_BUCKET"], os.environ["QUARANTINE_BUCKET"]
    out = {"objects": 0, "skipped_duplicates": 0, "valid": 0, "invalid": 0}
    for r in event.get("Records", []):
        bucket = r["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(r["s3"]["object"]["key"])
        etag = r["s3"]["object"].get("eTag", "")
        if not _claim(ddb, table, key, etag):
            out["skipped_duplicates"] += 1
            continue
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode()
        good: dict[str, list[dict]] = defaultdict(list)
        bad: list[dict] = []
        for n, line in enumerate(body.splitlines(), 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                bad.append({"line": n, "reason": f"invalid JSON: {exc.msg}", "raw": line[:500]})
                continue
            norm, reason = validate(rec)
            if norm:
                good[norm["date"]].append(norm)
            else:
                bad.append({"line": n, "reason": reason, "raw": line[:500]})
        name = key.rsplit("/", 1)[-1]
        for day, rows in good.items():
            s3.put_object(Bucket=curated, Key=f"orders/date={day}/{name}",
                          Body="\n".join(json.dumps(x) for x in rows).encode())
        if bad:
            s3.put_object(Bucket=quarantine, Key=f"orders/{name}",
                          Body="\n".join(json.dumps(x) for x in bad).encode())
        ddb.update_item(TableName=table, Key={"object_id": {"S": f"{key}#{etag}"}},
                        UpdateExpression="SET #s = :d, valid = :v, invalid = :i REMOVE expires_at",
                        ExpressionAttributeNames={"#s": "status"},
                        ExpressionAttributeValues={":d": {"S": "DONE"}, ":v": {"N": str(sum(map(len, good.values())))},
                                                   ":i": {"N": str(len(bad))}})
        out["objects"] += 1
        out["valid"] += sum(map(len, good.values()))
        out["invalid"] += len(bad)
    print(json.dumps({"event": "ingest", **out}))  # structured log line for CloudWatch
    return out


def summary_handler(event: dict, context=None) -> dict:
    s3, _ = _clients()
    curated = os.environ["CURATED_BUCKET"]
    day = (event.get("detail") or {}).get("date") or (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    agg = defaultdict(lambda: {"orders": 0, "amount_minor": 0})
    seen: set[int] = set()
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=curated, Prefix=f"orders/date={day}/"):
        for obj in page.get("Contents", []):
            for line in s3.get_object(Bucket=curated, Key=obj["Key"])["Body"].read().decode().splitlines():
                rec = json.loads(line)
                if rec["order_id"] in seen:       # the same order delivered in two files
                    continue
                seen.add(rec["order_id"])
                a = agg[f'{rec["currency"]}|{rec["category"]}']
                a["orders"] += 1
                a["amount_minor"] += rec["amount_minor"]
    summary = {"date": day, "orders": len(seen),
               "by_currency_category": [{"currency": k.split("|")[0], "category": k.split("|")[1], **v}
                                        for k, v in sorted(agg.items())]}
    s3.put_object(Bucket=curated, Key=f"summary/date={day}/summary.json", Body=json.dumps(summary).encode())
    print(json.dumps({"event": "summary", "date": day, "orders": len(seen)}))
    return summary
