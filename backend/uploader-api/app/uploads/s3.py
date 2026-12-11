"""S3 multipart helpers.

Separate clients let the API use an internal endpoint while presigned URLs use
a browser-reachable endpoint.
"""

import hashlib
import logging
import os
import re
from functools import lru_cache

import boto3
from botocore.config import Config

from app.config import settings
from app.db.models import ANONYMOUS_SUB

log = logging.getLogger(__name__)


def _client(endpoint: str | None):
    return boto3.client(
        "s3",
        # An empty endpoint selects standard AWS S3.
        endpoint_url=endpoint or None,
        region_name=settings.S3_REGION,
        aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
        aws_secret_access_key=(
            settings.AWS_SECRET_ACCESS_KEY.get_secret_value()
            if settings.AWS_SECRET_ACCESS_KEY
            else None
        ),
        config=Config(
            # Local S3 services require SigV4 and path-style addresses.
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            # botocore defaults to a minute each; an unreachable endpoint
            # should fail a request, not hold a worker thread that long.
            connect_timeout=5,
            read_timeout=60,
            retries={"mode": "standard"},
            # Automatic checksums break presigned PUTs on MinIO and rustfs.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )


def acl_kwargs() -> dict[str, str]:
    """Return the configured canned ACL, omitting an empty value."""
    return {"ACL": settings.S3_OBJECT_ACL} if settings.S3_OBJECT_ACL else {}


@lru_cache
def internal_client():
    """S3 client for in-network/server-side calls."""
    return _client(settings.S3_ENDPOINT)


@lru_cache
def external_client():
    """S3 client whose presigned URLs are reachable by the browser."""
    return _client(settings.S3_EXTERNAL_ENDPOINT or settings.S3_ENDPOINT)


def safe_filename(filename: str) -> str:
    """Make a filename safe to use in the pipeline's shell command."""
    base = os.path.basename((filename or "").strip())
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, "tif"
    stem = re.sub(r"[^A-Za-z0-9_-]", "-", stem).strip("-._") or "upload"
    ext = re.sub(r"[^A-Za-z0-9]", "", ext)[:8] or "tif"
    return f"{stem}.{ext}"


def key_owner_prefix(user_sub: str) -> str:
    """Hash the user identity so different subjects cannot share a prefix."""
    # A hash would not do: this appears in public asset URLs and subjects are
    # guessable, so it would be reversible.
    if user_sub == ANONYMOUS_SUB:
        return "anonymous"
    return "u-" + hashlib.sha256((user_sub or "").encode()).hexdigest()[:16]


def build_key(user_sub: str, upload_id: str, filename: str) -> str:
    """Build a key scoped by user and upload ID."""
    return f"{key_owner_prefix(user_sub)}/{upload_id}/{safe_filename(filename)}"


def upload_id_from_key(key: str) -> str:
    """Extract the upload ID from a build_key() key."""
    parts = key.split("/")
    return parts[-2] if len(parts) >= 2 else ""


def upload_prefix(key: str, upload_id: str) -> str:
    """Return the folder holding every file of one upload, from its build_key() key.

    Raises `ValueError` for any other shape: a short or foreign key would make
    the prefix cover other uploads, or the whole bucket.
    """
    parts = key.split("/")
    if len(parts) != 3 or not parts[0] or not parts[2] or parts[1] != upload_id:
        raise ValueError(f"{key!r} is not a key of upload {upload_id}")
    return f"{parts[0]}/{upload_id}/"


# The most keys one DeleteObjects call accepts.
_DELETE_BATCH = 1000


def delete_prefix(prefix: str) -> int:
    """Delete every object under an upload's prefix and return how many there were."""
    # Anything shorter than `<owner>/<upload id>/` covers other uploads.
    if prefix.count("/") != 2 or not prefix.endswith("/") or prefix.startswith("/"):
        raise ValueError(f"refusing to delete under {prefix!r}")
    client = internal_client()
    pages = client.get_paginator("list_objects_v2").paginate(
        Bucket=settings.S3_BUCKET,
        Prefix=prefix,
        PaginationConfig={"PageSize": _DELETE_BATCH},
    )
    removed = 0
    for page in pages:
        keys = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
        if not keys:
            continue
        result = client.delete_objects(
            Bucket=settings.S3_BUCKET, Delete={"Objects": keys, "Quiet": True}
        )
        # Quiet mode lists only the failures.
        if errors := result.get("Errors"):
            raise RuntimeError(
                f"Could not delete {len(errors)} objects under {prefix}: "
                f"{errors[0].get('Code')} {errors[0].get('Message')}"
            )
        removed += len(keys)
    return removed
