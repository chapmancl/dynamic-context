"""Names, paths and S3 keys for the files addon.

The owner of every key comes from the verified caller, never from a tool argument.
"""

import re
import urllib.parse
from typing import Tuple

from dynamic_mcp.addon import Caller

SPACES = {"workspace": "workspaces", "session": "sessions"}
MAX_PATH_CHARS = 512
_SEGMENT = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_BUCKET = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")


class PathError(ValueError):
    """A name, path or root that the files addon refuses."""


def validate_segment(segment: str, what: str) -> str:
    if not isinstance(segment, str) or segment in (".", "..") or not _SEGMENT.match(segment):
        raise PathError(f"{what} '{segment}' must be 1 to 64 letters, digits, '.', '_' or '-'")
    return segment


def validate_name(name: str) -> str:
    return validate_segment(name, "name")


def validate_path(path: str) -> str:
    """A relative file path: segments separated by '/', no '..', no absolute or empty segments."""
    if not isinstance(path, str):
        raise PathError("path must be text")
    if path == "":
        raise PathError("path is required")
    if len(path) > MAX_PATH_CHARS:
        raise PathError(f"path is longer than {MAX_PATH_CHARS} characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        raise PathError("path contains control characters")
    if "\\" in path:
        raise PathError("backslashes are not allowed in paths; use '/'")
    if path.startswith("/"):
        raise PathError("absolute paths are not allowed")
    segments = path.split("/")
    if any(segment == "" for segment in segments):
        raise PathError("paths may not contain empty segments")
    for segment in segments:
        validate_segment(segment, "path segment")
    return path


def validate_prefix(prefix: str) -> str:
    """A folder prefix for listing: '' for the top, otherwise a valid path with an optional trailing '/'."""
    if prefix in ("", None):
        return ""
    if not isinstance(prefix, str):
        raise PathError("prefix must be text")
    if prefix.endswith("/"):
        prefix = prefix[:-1]
    return validate_path(prefix) + "/"


def parse_root(root: str) -> Tuple[str, str]:
    """FILES_ROOT as (bucket, prefix). The prefix is '' or ends with '/'."""
    if not isinstance(root, str) or not root.startswith("s3://"):
        raise PathError("FILES_ROOT must be s3://<bucket>[/<prefix>]")
    bucket, _, prefix = root[len("s3://"):].partition("/")
    if not _BUCKET.match(bucket):
        raise PathError("FILES_ROOT has no valid bucket name")
    parts = [part for part in prefix.strip("/").split("/") if part] if prefix.strip("/") else []
    for part in parts:
        validate_segment(part, "FILES_ROOT prefix segment")
    return bucket, ("/".join(parts) + "/") if parts else ""


def owner_of(caller: Caller) -> str:
    """The folder name for the caller's files: the quoted agent name, safe as one S3 segment."""
    owner = urllib.parse.quote(caller.agent_name or "", safe="@._-")
    if not owner:
        raise PathError("the caller has no name")
    return owner


def folder_base(root_prefix: str, caller: Caller, space: str, name: str) -> str:
    """The S3 key prefix of one workspace or session folder owned by the caller."""
    if space not in SPACES:
        raise PathError("space must be 'workspace' or 'session'")
    validate_name(name)
    return f"{root_prefix}{SPACES[space]}/{owner_of(caller)}/{name}/"


def object_key(base: str, path: str) -> str:
    return base + validate_path(path)
