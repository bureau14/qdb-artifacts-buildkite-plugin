"""Small objects of the store, behind one interface over a bucket and its client.

Each small object takes one request and a listing takes one per page. Files of a step
travel through boto3's transfer manager in ``upload`` and ``download``.

Callers distinguish an absent object (None on read) and a competing write (False on a
failed precondition) from errors that boto3 raises.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass

from botocore.exceptions import ClientError

from . import layout
from .clients import s3_client, ssm_client
from .config import READ, StoreConfig, load_store_config

ABSENT = ("NoSuchKey", "404")
TAKEN = ("PreconditionFailed",)


@dataclass(frozen=True)
class Listed:
    """An object a listing names: its key, and when it was last written."""

    key: str
    last_modified: datetime.datetime


def error_code(error: ClientError) -> str | None:
    return error.response.get("Error", {}).get("Code")


@dataclass(frozen=True)
class Store:
    """A bucket, the client that reaches it, and the key prefix the destination names, which
    ``layout`` puts before every key."""

    client: object
    bucket: str
    prefix: str = ""

    def get_version(self, key: str) -> tuple[bytes, str] | None:
        """Read the body and its ETag together. Return None for an absent object."""
        try:
            # A separate HEAD could return a successor's tag for the producer we just read.
            response = self.client.get_object(Bucket=self.bucket, Key=key)
            return response["Body"].read(), response["ETag"]
        except ClientError as error:
            # A denied request tells us nothing about whether the object exists.
            if error_code(error) in ABSENT:
                return None
            raise

    def put(self, key: str, body: bytes, content_type: str) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType=content_type)

    def put_if_version(self, key: str, body: bytes, content_type: str, *, etag: str | None) -> bool:
        """Replace the observed version, or create an absent object when etag is None.
        Return False if the condition failed. Propagate other store errors.
        """
        # S3 and R2 expect the quoted ETag as returned by GetObject.
        condition = {"IfNoneMatch": "*"} if etag is None else {"IfMatch": etag}
        try:
            self.client.put_object(
                Bucket=self.bucket, Key=key, Body=body, ContentType=content_type, **condition
            )
            return True
        except ClientError as error:
            # A conflict (409) or concurrent deletion does not prove another writer
            # stored the key or failure record we need.
            if error_code(error) in TAKEN:
                return False
            raise

    def list(self, prefix: str) -> list[Listed]:
        """Every object directly under ``prefix``, which ends with "/", in key order.

        The delimiter "/" leaves out what lies deeper, so a listing of the latest
        files of one platform holds those files and no branch whose name goes on
        below it."""
        pages = self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=prefix, Delimiter="/"
        )
        return [
            Listed(item["Key"], item["LastModified"])
            for page in pages
            for item in page.get("Contents", [])
        ]

    def below(self, prefix: str) -> list[str]:
        """The name of every level directly under ``prefix`` that holds an object, in order: of
        ``<project>/<key>/`` its platforms and ``failures``, of ``<project>/<commit>-`` every
        key of that commit."""
        pages = self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=prefix, Delimiter="/"
        )
        found = (item["Prefix"] for page in pages for item in page.get("CommonPrefixes", []))
        return [level.rstrip("/").rsplit("/", 1)[-1] for level in found]


def destination_store(cfg: StoreConfig) -> Store:
    """The store of the destination ``cfg`` names."""
    return Store(s3_client(cfg), *layout.parse_destination(cfg.destination))


@dataclass(frozen=True)
class Opened:
    """The destination as a job opens it: its configuration, its store, and the SSM client the
    configuration was read with."""

    cfg: StoreConfig
    store: Store
    ssm: object


def open_destination(access: str = READ) -> Opened:
    """Open the destination a job's configuration names, for a caller that does ``access``
    (``config.READ`` or ``config.WRITE``), which decides the R2 key pair."""
    ssm = ssm_client()
    cfg = load_store_config(ssm, access)
    return Opened(cfg, destination_store(cfg), ssm)
