"""The file operations behind the files tools, the settings they read, and the addon's checks."""

import asyncio
import base64
import binascii
import logging
import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional

from dynamic_mcp.addon import Caller, CheckResult

from .paths import folder_base, object_key, owner_of, parse_root, validate_prefix
from .store import Conflict, FileStore, NotFound, ObjectInfo, S3Store

logger = logging.getLogger("dynamic_mcp_files")

ENCODINGS = ("utf-8", "base64")


@dataclass(frozen=True)
class FilesSettings:
    bucket: str
    prefix: str
    expire_days: int = 30
    max_read: int = 262144
    max_edit: int = 5242880

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "FilesSettings":
        env = os.environ if env is None else env
        bucket, prefix = parse_root(env.get("FILES_ROOT", ""))
        return cls(
            bucket=bucket,
            prefix=prefix,
            expire_days=_whole(env, "FILES_EXPIRE_DAYS", 30),
            max_read=_whole(env, "FILES_MAX_READ_BYTES", 262144),
            max_edit=_whole(env, "FILES_MAX_EDIT_BYTES", 5242880),
        )


def _whole(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "")
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise ValueError(f"{name} must be a whole number of at least 1")
    return value


class Files:
    """Each method takes the verified caller first; the owner folder comes from that caller only."""

    def __init__(self, store: FileStore, settings: FilesSettings):
        self.store = store
        self.settings = settings

    def _base(self, who: Caller, space: str, name: str) -> str:
        return folder_base(self.settings.prefix, who, space, name)

    async def _run(self, fn: Callable, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    def _audit(self, op: str, who: Caller, space: str, name: str, path: str, info: ObjectInfo) -> None:
        logger.info(
            "FILES_WRITE op=%s owner=%s space=%s name=%s path=%s size=%s etag=%s",
            op, owner_of(who), space, name, path, info.size, info.etag,
        )

    def _decode(self, body: bytes) -> str:
        try:
            return body.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("the file is binary or not UTF-8; pass encoding='base64' to read it") from None

    def _cap(self, data: bytes) -> tuple:
        if len(data) <= self.settings.max_read:
            return data, False
        return data[: self.settings.max_read], True

    def _encode(self, content: str, encoding: str) -> bytes:
        if encoding == "base64":
            try:
                return base64.b64decode(content, validate=True)
            except (binascii.Error, ValueError):
                raise ValueError("content is not valid base64") from None
        if encoding == "utf-8":
            return content.encode("utf-8")
        raise ValueError(f"encoding must be one of {ENCODINGS}")

    def _too_large(self, size: Optional[int]) -> None:
        if size is not None and size > self.settings.max_edit:
            raise ValueError(
                f"the file is {size} bytes, larger than FILES_MAX_EDIT_BYTES ({self.settings.max_edit})"
            )

    async def _exists(self, key: str) -> bool:
        try:
            await self._run(self.store.head, key)
            return True
        except NotFound:
            return False

    async def list_files(self, who: Caller, space: str, name: str, prefix: str = "", limit: int = 200,
                         continuation: Optional[str] = None) -> Dict[str, Any]:
        who.require("read")
        base = self._base(who, space, name)
        sub = validate_prefix(prefix)
        limit = max(1, min(int(limit), 1000))
        page = await self._run(self.store.list, base + sub, limit, continuation)
        files = [
            {"path": f.key[len(base):], "size": f.size, "modified": f.modified, "etag": f.etag}
            for f in page.files
            if f.key != base + sub
        ]
        folders = [key[len(base):] for key in page.folders]
        return {"files": files, "folders": folders, "next": page.next}

    async def file_info(self, who: Caller, space: str, name: str, path: str) -> Dict[str, Any]:
        who.require("read")
        info = await self._run(self.store.head, object_key(self._base(who, space, name), path))
        return {"path": path, "size": info.size, "modified": info.modified,
                "content_type": info.content_type, "etag": info.etag}

    async def read_file(self, who: Caller, space: str, name: str, path: str, start_line: Optional[int] = None,
                        end_line: Optional[int] = None, offset: Optional[int] = None,
                        length: Optional[int] = None, encoding: str = "utf-8") -> Dict[str, Any]:
        who.require("read")
        if encoding not in ENCODINGS:
            raise ValueError(f"encoding must be one of {ENCODINGS}")
        key = object_key(self._base(who, space, name), path)
        info = await self._run(self.store.head, key)
        lines_requested = start_line is not None or end_line is not None

        if offset is not None or length is not None:
            if lines_requested:
                raise ValueError("use line numbers or offset and length, not both")
            start = int(offset or 0)
            if start < 0:
                raise ValueError("offset must not be negative")
            wanted = min(int(length or self.settings.max_read), self.settings.max_read)
            if wanted < 1:
                raise ValueError("length must be at least 1")
            size = info.size or 0
            body = b""
            if start < size:
                end = min(start + wanted, size) - 1
                body, _ = await self._run(self.store.get, key, (start, end))
            elif start > size:
                raise ValueError("offset is past the end of the file")
            if encoding == "base64":
                text = base64.b64encode(body).decode("ascii")
            else:
                text = self._decode(body)
            truncated = start + len(body) < size
            return {"text": text, "etag": info.etag, "size": info.size, "truncated": truncated}

        self._too_large(info.size)
        body, got = await self._run(self.store.get, key)
        if encoding == "base64":
            if lines_requested:
                raise ValueError("line numbers need encoding utf-8")
            data, truncated = self._cap(body)
            return {"text": base64.b64encode(data).decode("ascii"), "etag": got.etag,
                    "size": got.size, "truncated": truncated}

        all_lines = self._decode(body).splitlines(keepends=True)
        selected = all_lines
        if lines_requested:
            first = int(start_line or 1)
            last = int(end_line or len(all_lines))
            if first < 1 or last < first:
                raise ValueError("line numbers must start at 1 and end at or after the start")
            selected = all_lines[first - 1:last]
        data, truncated = self._cap("".join(selected).encode("utf-8"))
        return {"text": data.decode("utf-8", errors="ignore"), "etag": got.etag, "size": got.size,
                "lines": len(all_lines), "truncated": truncated}

    async def write_file(self, who: Caller, space: str, name: str, path: str, content: str,
                         encoding: str = "utf-8", if_match: Optional[str] = None,
                         overwrite: bool = False) -> Dict[str, Any]:
        who.require("write")
        key = object_key(self._base(who, space, name), path)
        body = self._encode(content, encoding)
        self._too_large(len(body))
        if if_match is not None:
            created = False
            info = await self._run(self.store.put, key, body, if_match=if_match)
        elif overwrite:
            created = not await self._exists(key)
            info = await self._run(self.store.put, key, body)
        else:
            created = True
            info = await self._run(self.store.put, key, body, if_none_match=True)
        self._audit("write", who, space, name, path, info)
        return {"path": path, "etag": info.etag, "size": len(body), "created": created}

    async def edit_file(self, who: Caller, space: str, name: str, path: str, old_text: str, new_text: str,
                        if_match: Optional[str] = None) -> Dict[str, Any]:
        who.require("write")
        key = object_key(self._base(who, space, name), path)
        if not isinstance(old_text, str) or old_text == "":
            raise ValueError("old_text is required")
        if not isinstance(new_text, str):
            raise ValueError("new_text must be text")
        head = await self._run(self.store.head, key)
        self._too_large(head.size)
        body, got = await self._run(self.store.get, key)
        if if_match is not None and if_match != got.etag:
            raise Conflict(got.etag)
        text = self._decode(body)
        count = text.count(old_text)
        if count == 0:
            raise ValueError("old_text was not found in the file")
        if count > 1:
            raise ValueError(f"old_text matches {count} places; make it unique")
        updated = text.replace(old_text, new_text, 1).encode("utf-8")
        self._too_large(len(updated))
        info = await self._run(self.store.put, key, updated, if_match=got.etag)
        self._audit("edit", who, space, name, path, info)
        return {"path": path, "etag": info.etag, "size": len(updated)}

    async def copy_file(self, who: Caller, space: str, name: str, src: str, dst: str,
                        dst_space: Optional[str] = None, dst_name: Optional[str] = None,
                        overwrite: bool = False) -> Dict[str, Any]:
        who.require("write")
        src_key = object_key(self._base(who, space, name), src)
        dst_key = object_key(self._base(who, dst_space or space, dst_name or name), dst)
        head = await self._run(self.store.head, src_key)
        self._too_large(head.size)
        body, _ = await self._run(self.store.get, src_key)
        if overwrite:
            info = await self._run(self.store.put, dst_key, body)
        else:
            info = await self._run(self.store.put, dst_key, body, if_none_match=True)
        self._audit("copy", who, dst_space or space, dst_name or name, dst, info)
        return {"path": dst, "etag": info.etag}

    async def delete_file(self, who: Caller, space: str, name: str, path: str,
                          if_match: Optional[str] = None) -> Dict[str, Any]:
        who.require("write")
        key = object_key(self._base(who, space, name), path)
        head = await self._run(self.store.head, key)
        if if_match is not None and if_match != head.etag:
            raise Conflict(head.etag)
        await self._run(self.store.delete, key, if_match=if_match)
        self._audit("delete", who, space, name, path, head)
        return {"deleted": True}


def check_files(env: Mapping[str, str], make_store: Callable[[str], FileStore] = S3Store) -> List[CheckResult]:
    """The lines for ``dynamic-mcp check``: settings, bucket reachability and the expiry rule."""
    try:
        settings = FilesSettings.from_env(env)
    except ValueError as error:
        return [CheckResult("files settings", "FAIL", str(error))]
    results = [CheckResult("files settings", "PASS", f"root s3://{settings.bucket}/{settings.prefix}")]
    store = make_store(settings.bucket)
    try:
        store.check_bucket(settings.prefix)
    except Exception as error:
        results.append(CheckResult("files bucket", "FAIL", f"bucket unreachable or forbidden: {error}"[:300]))
        return results
    results.append(CheckResult("files bucket", "PASS", f"bucket {settings.bucket} reachable"))

    where = settings.prefix or "the bucket"
    try:
        rules = store.lifecycle_rules()
    except Exception as error:
        results.append(CheckResult("files lifecycle", "WARN", f"cannot read lifecycle rules: {error}"[:300]))
        return results
    if any(_expires_root(rule, settings) for rule in rules):
        results.append(CheckResult("files lifecycle", "PASS", f"an enabled rule expires {where} within {settings.expire_days} days"))
    else:
        results.append(CheckResult(
            "files lifecycle", "WARN",
            f"no enabled lifecycle rule expires {where} within {settings.expire_days} days; files will not expire",
        ))
    return results


def _expires_root(rule: Mapping[str, Any], settings: FilesSettings) -> bool:
    if rule.get("Status") != "Enabled":
        return False
    rule_prefix = (rule.get("Filter") or {}).get("Prefix", rule.get("Prefix", "")) or ""
    if not settings.prefix.startswith(rule_prefix):
        return False
    days = (rule.get("Expiration") or {}).get("Days")
    return days is not None and int(days) <= settings.expire_days
