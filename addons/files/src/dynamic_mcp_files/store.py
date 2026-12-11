"""Storage for the files addon: the FileStore protocol and its S3 implementation."""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Protocol, Tuple

import boto3
from botocore.exceptions import ClientError


class Conflict(Exception):
    """The object changed, or already exists, so the write was refused."""

    def __init__(self, current_etag: Optional[str]):
        super().__init__("conflict")
        self.current_etag = current_etag


class NotFound(Exception):
    """The object does not exist."""


@dataclass(frozen=True)
class ObjectInfo:
    key: str
    size: Optional[int]
    etag: str
    modified: Optional[str] = None
    content_type: Optional[str] = None


@dataclass(frozen=True)
class ListPage:
    files: List[ObjectInfo]
    folders: List[str]
    next: Optional[str]


class FileStore(Protocol):
    """The operations the files tools need. Conditions are enforced by the store."""

    def list(self, prefix: str, limit: int, continuation: Optional[str]) -> ListPage: ...

    def head(self, key: str) -> ObjectInfo: ...

    def get(self, key: str, byte_range: Optional[Tuple[int, int]] = None) -> Tuple[bytes, ObjectInfo]: ...

    def put(
        self,
        key: str,
        body: bytes,
        *,
        if_match: Optional[str] = None,
        if_none_match: bool = False,
        content_type: Optional[str] = None,
    ) -> ObjectInfo: ...

    def delete(self, key: str, *, if_match: Optional[str] = None) -> None: ...

    def check_bucket(self, prefix: str) -> None: ...

    def lifecycle_rules(self) -> List[Dict[str, Any]]: ...


def _status(error: ClientError) -> int:
    return int(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code", ""))


class S3Store:
    """FileStore over one S3 bucket. Conditional writes use If-Match and If-None-Match."""

    def __init__(self, bucket: str, client=None):
        self.bucket = bucket
        self.s3 = client or boto3.client("s3")

    @staticmethod
    def _info(key: str, response: Dict[str, Any]) -> ObjectInfo:
        modified = response.get("LastModified")
        return ObjectInfo(
            key=key,
            size=int(response.get("ContentLength", 0)),
            etag=response.get("ETag", ""),
            modified=modified.isoformat() if modified else None,
            content_type=response.get("ContentType"),
        )

    def list(self, prefix: str, limit: int, continuation: Optional[str]) -> ListPage:
        kwargs: Dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix, "Delimiter": "/", "MaxKeys": limit}
        if continuation:
            kwargs["ContinuationToken"] = continuation
        response = self.s3.list_objects_v2(**kwargs)
        files = [self._info(item["Key"], {**item, "ContentLength": item["Size"]}) for item in response.get("Contents", [])]
        folders = [item["Prefix"] for item in response.get("CommonPrefixes", [])]
        return ListPage(files=files, folders=folders, next=response.get("NextContinuationToken"))

    def head(self, key: str) -> ObjectInfo:
        try:
            response = self.s3.head_object(Bucket=self.bucket, Key=key)
        except ClientError as error:
            if _status(error) == 404:
                raise NotFound(key) from None
            raise
        return self._info(key, response)

    def get(self, key: str, byte_range: Optional[Tuple[int, int]] = None) -> Tuple[bytes, ObjectInfo]:
        kwargs: Dict[str, Any] = {}
        if byte_range is not None:
            start, end = byte_range
            kwargs["Range"] = f"bytes={start}-{end}"
        try:
            response = self.s3.get_object(Bucket=self.bucket, Key=key, **kwargs)
        except ClientError as error:
            if _status(error) == 404 or _code(error) == "NoSuchKey":
                raise NotFound(key) from None
            if _status(error) == 416:
                raise ValueError("offset is past the end of the file") from None
            raise
        body = response["Body"].read()
        return body, self._info(key, response)

    def _current_etag(self, key: str) -> Optional[str]:
        try:
            return self.head(key).etag
        except NotFound:
            return None

    def put(
        self,
        key: str,
        body: bytes,
        *,
        if_match: Optional[str] = None,
        if_none_match: bool = False,
        content_type: Optional[str] = None,
    ) -> ObjectInfo:
        kwargs: Dict[str, Any] = {}
        if if_match is not None:
            kwargs["IfMatch"] = if_match
        if if_none_match:
            kwargs["IfNoneMatch"] = "*"
        if content_type:
            kwargs["ContentType"] = content_type
        try:
            response = self.s3.put_object(Bucket=self.bucket, Key=key, Body=body, **kwargs)
        except ClientError as error:
            if _status(error) in (409, 412):
                raise Conflict(self._current_etag(key)) from None
            if _status(error) == 404 and if_match is not None:
                raise NotFound(key) from None
            raise
        return ObjectInfo(key=key, size=len(body), etag=response.get("ETag", ""), content_type=content_type)

    def delete(self, key: str, *, if_match: Optional[str] = None) -> None:
        kwargs: Dict[str, Any] = {}
        if if_match is not None:
            kwargs["IfMatch"] = if_match
        try:
            self.s3.delete_object(Bucket=self.bucket, Key=key, **kwargs)
        except ClientError as error:
            if _status(error) in (409, 412):
                raise Conflict(self._current_etag(key)) from None
            if _status(error) == 404:
                raise NotFound(key) from None
            raise

    def check_bucket(self, prefix: str) -> None:
        # A list under the root prefix is what the IAM policy allows; head_bucket carries no prefix and is denied.
        self.s3.list_objects_v2(Bucket=self.bucket, Prefix=prefix, MaxKeys=1)

    def lifecycle_rules(self) -> List[Dict[str, Any]]:
        try:
            response = self.s3.get_bucket_lifecycle_configuration(Bucket=self.bucket)
        except ClientError as error:
            if _code(error) == "NoSuchLifecycleConfiguration":
                return []
            raise
        return list(response.get("Rules", []))
