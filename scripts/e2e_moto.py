"""End-to-end without an AWS account.

1. Start moto's AWS emulator.
2. `tofu apply` the real infrastructure code against it.
3. Upload order files to the raw bucket the apply created, and run the Lambda
   code with the exact environment the infrastructure gave it. moto can create
   Lambda functions but needs Docker to invoke them, so the handler runs in
   this process against the emulated S3/DynamoDB.
4. Re-deliver an event (S3 delivers at least once) and check it is skipped.
5. A re-plan must show no drift except documented emulator gaps, then `tofu destroy`.
Writes results/e2e_moto.json.
"""
from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
INFRA = ROOT / "infra"
TOFU = os.environ.get("TOFU", shutil.which("tofu") or "/opt/tofu/tofu")
PORT = int(os.environ.get("MOTO_PORT", "5055"))
ENDPOINT = f"http://127.0.0.1:{PORT}"
# Attributes moto accepts on create but does not return on read (not real drift on AWS).
KNOWN_EMULATOR_GAPS = {
    "aws_lambda_function.ingest.dead_letter_config",
    "aws_lambda_function.summary.dead_letter_config",
}


def tofu(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = dict(os.environ, TF_IN_AUTOMATION="1", TF_CLI_ARGS="-no-color")
    return subprocess.run([TOFU, *args], cwd=INFRA, env=env, check=check, capture_output=True, text=True)


def make_file(n: int, seed: int, day: datetime) -> tuple[str, dict]:
    rng = random.Random(seed)
    lines, expect = [], {"valid": 0, "invalid": 0}
    for i in range(n):
        rec = {"order_id": seed * 100_000 + i, "amount": round(rng.lognormvariate(3.3, 0.8), 2),
               "currency": rng.choice(["BDT", "USD", "EUR", "INR"]),
               "category": rng.choice(["electronics", "fashion", "grocery", "books", "home"]),
               "ts": (day + timedelta(seconds=rng.randrange(86_400))).isoformat()}
        r = rng.random()
        if r < 0.005:
            lines.append('{"order_id": 1, "amount": ')          # truncated JSON
            expect["invalid"] += 1
            continue
        if r < 0.010:
            rec["amount"] = -rec["amount"]
        elif r < 0.015:
            rec["currency"] = "XYZ"
        elif r < 0.020:
            rec["ts"] = rec["ts"].replace("+00:00", "")              # no timezone
        else:
            expect["valid"] += 1
            lines.append(json.dumps(rec))
            continue
        expect["invalid"] += 1
        lines.append(json.dumps(rec))
    return "\n".join(lines), expect


def main() -> dict:
    from moto.server import ThreadedMotoServer

    subprocess.run([sys.executable, str(ROOT / "scripts" / "build_lambda.py")], check=True)
    srv = ThreadedMotoServer(port=PORT, verbose=False)
    srv.start()
    for state in INFRA.glob("terraform.tfstate*"):
        state.unlink()
    out: dict = {}
    try:
        tofu("init", "-input=false")
        # The full configuration, alarms included, must plan cleanly.
        full = tofu("plan", "-input=false", "-var-file=envs/dev.tfvars", f"-var=aws_endpoint={ENDPOINT}")
        out["full_plan"] = [x for x in full.stdout.splitlines() if x.startswith("Plan:")][-1].strip()
        t = time.perf_counter()
        ap = tofu("apply", "-auto-approve", "-input=false", "-var-file=envs/dev.tfvars",
                  f"-var=aws_endpoint={ENDPOINT}", "-var=create_alarms=false")
        out["apply_seconds"] = round(time.perf_counter() - t, 1)
        summary_line = [x for x in ap.stdout.splitlines() if "Apply complete" in x][-1]
        out["apply"] = summary_line.strip()
        state = json.loads(tofu("show", "-json").stdout)
        res = state["values"]["root_module"]["resources"]
        out["resources_managed"] = sum(1 for r in res if r["mode"] == "managed")
        o = {k: v["value"] for k, v in json.loads(tofu("output", "-json").stdout).items()}

        os.environ.update(AWS_ENDPOINT_URL=ENDPOINT, AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test",
                          AWS_DEFAULT_REGION="us-east-1", CURATED_BUCKET=o["curated_bucket"],
                          QUARANTINE_BUCKET=o["quarantine_bucket"], IDEMPOTENCY_TABLE=o["idempotency_table"])
        sys.path.insert(0, str(ROOT))
        from pipeline.handlers import ingest_handler, summary_handler

        s3 = boto3.client("s3", endpoint_url=ENDPOINT)
        lam = boto3.client("lambda", endpoint_url=ENDPOINT)
        cfg = lam.get_function_configuration(FunctionName=o["ingest_function"])
        out["deployed_ingest_env_matches"] = (cfg["Environment"]["Variables"]["CURATED_BUCKET"]
                                              == o["curated_bucket"])
        notif = s3.get_bucket_notification_configuration(Bucket=o["raw_bucket"])
        out["s3_trigger_configured"] = bool(notif.get("LambdaFunctionConfigurations"))

        day = datetime(2026, 11, 30, tzinfo=UTC)
        expected = {"valid": 0, "invalid": 0}
        events = []
        for k in range(3):
            body, exp = make_file(2_000, k + 1, day)
            key = f"incoming/orders-{k + 1}.jsonl"
            put = s3.put_object(Bucket=o["raw_bucket"], Key=key, Body=body.encode())
            events.append({"Records": [{"s3": {"bucket": {"name": o["raw_bucket"]},
                                               "object": {"key": key, "eTag": put["ETag"].strip('"')}}}]})
            for kk in expected:
                expected[kk] += exp[kk]
        got = {"valid": 0, "invalid": 0, "skipped_duplicates": 0}
        for ev in events:
            r = ingest_handler(ev)
            got["valid"] += r["valid"]
            got["invalid"] += r["invalid"]
        redelivery = ingest_handler(events[0])          # at-least-once delivery
        summary = summary_handler({"detail": {"date": day.date().isoformat()}})
        quarantined = s3.list_objects_v2(Bucket=o["quarantine_bucket"], Prefix="orders/")["KeyCount"]
        reasons: dict[str, int] = {}
        for obj in s3.list_objects_v2(Bucket=o["quarantine_bucket"], Prefix="orders/")["Contents"]:
            for line in s3.get_object(Bucket=o["quarantine_bucket"], Key=obj["Key"])["Body"].read().splitlines():
                reason = json.loads(line)["reason"].split(":")[0]
                reasons[reason] = reasons.get(reason, 0) + 1
        out["data"] = {"records_sent": 6_000, "expected": expected, "got": got,
                       "redelivered_event": redelivery, "summary_orders": summary["orders"],
                       "quarantine_files": quarantined, "quarantine_reasons": reasons,
                       "counts_match": got["valid"] == expected["valid"] and got["invalid"] == expected["invalid"]
                       and summary["orders"] == expected["valid"] and redelivery["skipped_duplicates"] == 1}

        # Drift check: re-plan and list every attribute that would change.
        tofu("plan", "-input=false", "-out=drift.plan", "-var-file=envs/dev.tfvars",
             f"-var=aws_endpoint={ENDPOINT}", "-var=create_alarms=false")
        plan = json.loads(tofu("show", "-json", "drift.plan").stdout)
        (INFRA / "drift.plan").unlink()
        diffs = []
        for rc in plan.get("resource_changes", []):
            if rc["change"]["actions"] == ["no-op"]:
                continue
            before, after = rc["change"]["before"] or {}, rc["change"]["after"] or {}
            for attr in sorted(set(before) | set(after)):
                if before.get(attr) != after.get(attr) and attr not in rc["change"].get("after_unknown", {}):
                    diffs.append(f'{rc["address"]}.{attr}')
        unexpected = [d for d in diffs if d not in KNOWN_EMULATOR_GAPS]
        out["drift"] = {"changed_attributes": diffs, "known_emulator_gaps": sorted(set(diffs) & KNOWN_EMULATOR_GAPS),
                        "unexpected": unexpected}
        t = time.perf_counter()
        ds = tofu("destroy", "-auto-approve", "-input=false", "-var-file=envs/dev.tfvars",
                  f"-var=aws_endpoint={ENDPOINT}", "-var=create_alarms=false")
        out["destroy"] = [x for x in ds.stdout.splitlines() if "Destroy complete" in x][-1].strip()
        out["destroy_seconds"] = round(time.perf_counter() - t, 1)
    except subprocess.CalledProcessError as exc:
        print(exc.stdout[-3000:], exc.stderr[-3000:], file=sys.stderr)
        raise
    finally:
        srv.stop()
    (ROOT / "results").mkdir(exist_ok=True)
    (ROOT / "results" / "e2e_moto.json").write_text(json.dumps(out, indent=2))
    return out


if __name__ == "__main__":
    res = main()
    print(json.dumps(res, indent=2))
    ok = res["data"]["counts_match"] and not res["drift"]["unexpected"]
    sys.exit(0 if ok else 1)
