"""Package the Lambda code (pipeline/ only; boto3 is in the Lambda runtime).

Deterministic zip: fixed timestamps and sorted entries, so the same code always
gives the same hash and OpenTofu only redeploys when the code really changed.
"""
import hashlib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "build" / "lambda.zip"


def build() -> Path:
    OUT.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted((ROOT / "pipeline").rglob("*.py")):
            info = zipfile.ZipInfo(str(f.relative_to(ROOT)), date_time=(2026, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            z.writestr(info, f.read_bytes(), zipfile.ZIP_DEFLATED)
    return OUT


if __name__ == "__main__":
    p = build()
    print(p, hashlib.sha256(p.read_bytes()).hexdigest()[:16])
