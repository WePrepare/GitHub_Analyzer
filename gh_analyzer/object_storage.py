"""Create-only R2 archives for pinned GitHub trees."""
from __future__ import annotations

import io
import json
import os
import tempfile
import zipfile

from . import inventory, snapshot
from .redaction import is_secret_file, safe_text

MAX_ARCHIVE_TEXT_BYTES = 32 * 1024 * 1024
MAX_FILE_BYTES = 2 * 1024 * 1024


class SnapshotStore:
    def __init__(self, client, bucket: str):
        self.client = client
        self.bucket = bucket

    @classmethod
    def configured(cls) -> SnapshotStore | None:
        bucket = os.environ.get("GHA_R2_BUCKET")
        if not bucket:
            return None
        endpoint = os.environ.get("GHA_R2_ENDPOINT_URL")
        if not endpoint or not endpoint.startswith("https://"):
            raise ValueError("GHA_R2_ENDPOINT_URL must be an HTTPS R2 endpoint.")
        import boto3
        from botocore.config import Config

        return cls(boto3.client(
            "s3", endpoint_url=endpoint, region_name="auto",
            config=Config(request_checksum_calculation="when_required",
                          response_checksum_validation="when_required",
                          connect_timeout=5, read_timeout=20),
        ), bucket)

    def put(self, record_id: str, snap: snapshot.Snapshot) -> str:
        key = f"derived_features/{record_id}/{snap.sha}.zip"
        with tempfile.TemporaryFile() as data:
            _write_archive(data, snap)
            size = data.tell()
            data.seek(0)
            self.client.put_object(
                Bucket=self.bucket, Key=key, Body=data, ContentLength=size, IfNoneMatch="*",
                ContentType="application/zip", Metadata={"retention_class": "derived_features", "git_sha": snap.sha},
            )
        return key

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)


def _write_archive(data: io.BufferedIOBase, snap: snapshot.Snapshot) -> None:
    tracked = snapshot.git(snap.root, "ls-files", "-z").split("\0")
    included = 0
    skipped = 0
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(set(filter(None, tracked))):
            path = snap.root / name
            if (inventory.path_excluded(name) or is_secret_file(name) or path.is_symlink()
                    or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES):
                skipped += 1
                continue
            try:
                text = path.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                skipped += 1
                continue
            if "\0" in text:
                skipped += 1
                continue
            clean = safe_text(text, path=name).encode()
            if included + len(clean) > MAX_ARCHIVE_TEXT_BYTES:
                skipped += 1
                continue
            archive.writestr(f"tree/{name}", clean)
            included += len(clean)
        archive.writestr("snapshot.json", json.dumps({
            "sha": snap.sha, "repository": snap.repo, "kind": "redacted-text", "skipped_files": skipped,
        }))
