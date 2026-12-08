"""Upload local NJ Stat Cast JSON caches to the configured S3 bucket.

Uses the same env / Streamlit-secrets settings as cache_storage.py.
Falls back to the default AWS credential chain when access keys are omitted
(e.g. after `aws configure`).

Usage (from repo root):
  py -3 scripts/upload_caches_to_s3.py
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from cache_storage import get_s3_settings, iter_upload_pairs  # noqa: E402


def main() -> int:
    settings = get_s3_settings()
    if not settings.bucket:
        print("No NJ_S3_BUCKET / default bucket configured.", file=sys.stderr)
        return 1

    pairs = iter_upload_pairs(PROJECT_DIR)
    if not pairs:
        print("No local cache JSON files found to upload.")
        return 0

    try:
        import boto3
        from botocore.exceptions import ClientError, NoCredentialsError
    except ImportError:
        print("boto3 is required: py -3 -m pip install boto3", file=sys.stderr)
        return 1

    client_kwargs: dict[str, str] = {"region_name": settings.region}
    if settings.access_key_id and settings.secret_access_key:
        client_kwargs["aws_access_key_id"] = settings.access_key_id
        client_kwargs["aws_secret_access_key"] = settings.secret_access_key
    client = boto3.client("s3", **client_kwargs)

    ok = 0
    for path, key in pairs:
        try:
            client.upload_file(str(path), settings.bucket, key)
            print(f"Uploaded {path.name} -> s3://{settings.bucket}/{key}")
            ok += 1
        except (ClientError, NoCredentialsError, OSError) as exc:
            print(f"Failed {path.name}: {exc}", file=sys.stderr)
    print(f"Done: {ok}/{len(pairs)} files uploaded.")
    return 0 if ok == len(pairs) else 1


if __name__ == "__main__":
    raise SystemExit(main())
