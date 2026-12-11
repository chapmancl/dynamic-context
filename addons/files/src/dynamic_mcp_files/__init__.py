"""The files addon: S3 file tools scoped to each caller's own workspaces and sessions, served at /files/mcp."""

import logging
import os
from typing import Annotated, Any, Dict, List, Optional

from dynamic_mcp.addon import AddonInfo, CheckResult, Setting, caller
from dynamic_mcp.server.base import ToolModule
from fastapi import Depends
from fastmcp.server.dependencies import AccessToken, get_access_token

from .store import Conflict, NotFound, S3Store
from .tools import Files, FilesSettings, check_files

logger = logging.getLogger("dynamic_mcp_files")

__all__ = ["FilesModule"]

_SPACE = {"type": "string", "enum": ["workspace", "session"], "description": "Workspace or session folder."}
_NAME = {"type": "string", "description": "Workspace name or session id (letters, digits, '.', '_', '-')."}
_PATH = {"type": "string", "description": "File path inside the folder, '/' separated."}
_MATCH = {"type": "string", "description": "ETag from an earlier read; the write fails if the file changed."}


def _spec(name: str, description: str, properties: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
    return {"toolSpec": {"name": name, "description": description,
                         "inputSchema": {"json": {"type": "object", "properties": properties, "required": required}}}}


class FilesModule(ToolModule):
    """Owner-only file tools on S3. Pods run without MongoDB; tokens are checked through the memory pod."""

    info = AddonInfo(
        name="files",
        version="0.1.0",
        contract_version=1,
        summary="Files in S3, kept in each caller's own workspace and session folders.",
        settings=(
            Setting("FILES_ROOT", "S3 location, s3://<bucket>[/<prefix>].", required=True),
            Setting("FILES_EXPIRE_DAYS", "Days before a file expires; the bucket lifecycle rule must match. Default 30."),
            Setting("FILES_MAX_READ_BYTES", "Most text returned by one read. Default 262144."),
            Setting("FILES_MAX_EDIT_BYTES", "Largest object written, edited, copied or read by line. Default 5242880."),
        ),
        scopes=("read", "write"),
        cloud_permissions=(
            "s3:ListBucket",
            "s3:GetObject",
            "s3:PutObject",
            "s3:DeleteObject",
            "s3:GetBucketLocation",
            "s3:GetLifecycleConfiguration",
        ),
    )

    def __init__(self):
        super().__init__()
        self.route_docs = ["GET  /files/mcp  (S3 files in workspace and session folders)"]
        self.files: Optional[Files] = None

    def register_tools(self) -> None:
        settings = FilesSettings.from_env()
        files = Files(S3Store(settings.bucket), settings)
        self.files = files

        @self.tool(name="list_files")
        async def list_files(space: str, name: str, prefix: str = "", limit: int = 200,
                             continuation: Optional[str] = None,
                             token: Annotated[AccessToken, Depends(get_access_token)] = None) -> dict:
            """List files and folders in one workspace or session folder."""
            return await self._run("read", files.list_files, token, space, name,
                                   prefix=prefix, limit=limit, continuation=continuation)

        @self.tool(name="file_info")
        async def file_info(space: str, name: str, path: str,
                            token: Annotated[AccessToken, Depends(get_access_token)] = None) -> dict:
            """Size, modified time, content type and ETag of one file."""
            return await self._run("read", files.file_info, token, space, name, path)

        @self.tool(name="read_file")
        async def read_file(space: str, name: str, path: str, start_line: Optional[int] = None,
                            end_line: Optional[int] = None, offset: Optional[int] = None,
                            length: Optional[int] = None, encoding: str = "utf-8",
                            token: Annotated[AccessToken, Depends(get_access_token)] = None) -> dict:
            """Read a file, or a line range, or a byte range. Binary needs encoding='base64'."""
            return await self._run("read", files.read_file, token, space, name, path,
                                   start_line=start_line, end_line=end_line, offset=offset,
                                   length=length, encoding=encoding)

        @self.tool(name="write_file")
        async def write_file(space: str, name: str, path: str, content: str, encoding: str = "utf-8",
                             if_match: Optional[str] = None, overwrite: bool = False,
                             token: Annotated[AccessToken, Depends(get_access_token)] = None) -> dict:
            """Create a file. An existing file needs if_match (its ETag) or overwrite=true."""
            return await self._run("write", files.write_file, token, space, name, path, content,
                                   encoding=encoding, if_match=if_match, overwrite=overwrite)

        @self.tool(name="edit_file")
        async def edit_file(space: str, name: str, path: str, old_text: str, new_text: str,
                            if_match: Optional[str] = None,
                            token: Annotated[AccessToken, Depends(get_access_token)] = None) -> dict:
            """Replace one occurrence of old_text. old_text must match exactly once."""
            return await self._run("write", files.edit_file, token, space, name, path, old_text, new_text,
                                   if_match=if_match)

        @self.tool(name="copy_file")
        async def copy_file(space: str, name: str, src: str, dst: str, dst_space: Optional[str] = None,
                            dst_name: Optional[str] = None, overwrite: bool = False,
                            token: Annotated[AccessToken, Depends(get_access_token)] = None) -> dict:
            """Copy a file within the caller's own folders."""
            return await self._run("write", files.copy_file, token, space, name, src, dst,
                                   dst_space=dst_space, dst_name=dst_name, overwrite=overwrite)

        @self.tool(name="delete_file")
        async def delete_file(space: str, name: str, path: str, if_match: Optional[str] = None,
                              token: Annotated[AccessToken, Depends(get_access_token)] = None) -> dict:
            """Delete a file. There is no undo."""
            return await self._run("write", files.delete_file, token, space, name, path, if_match=if_match)

    async def _run(self, scope: str, method, token, *args, **kwargs) -> dict:
        """Verify the caller, check the scope, and turn failures into error results."""
        try:
            who = caller(token)
            who.require(scope)
            return await method(who, *args, **kwargs)
        except Conflict as error:
            return {"error": "conflict", "current_etag": error.current_etag}
        except NotFound:
            return {"error": "file not found"}
        except (ValueError, PermissionError) as error:
            return {"error": str(error)}
        except Exception:
            logger.exception("files tool failed")
            return {"error": "the files operation failed"}

    def prepare_call(self, token, tool_name: str, kwargs: dict) -> dict:
        kwargs.setdefault("token", token)
        return kwargs

    def toolspecs(self) -> List[Dict[str, Any]]:
        encoding = {"type": "string", "enum": ["utf-8", "base64"], "description": "Text or base64 content."}
        return [
            _spec("list_files", "List files and folders in a workspace or session folder.", {
                "space": _SPACE, "name": _NAME,
                "prefix": {"type": "string", "description": "Folder inside the workspace; empty for the top."},
                "limit": {"type": "integer", "description": "Most entries to return (1-1000)."},
                "continuation": {"type": "string", "description": "Token from an earlier list's next."},
            }, ["space", "name"]),
            _spec("file_info", "Size, modified time and ETag of one file.", {
                "space": _SPACE, "name": _NAME, "path": _PATH}, ["space", "name", "path"]),
            _spec("read_file", "Read a file, a line range, or a byte range (offset and length).", {
                "space": _SPACE, "name": _NAME, "path": _PATH,
                "start_line": {"type": "integer"}, "end_line": {"type": "integer"},
                "offset": {"type": "integer"}, "length": {"type": "integer"}, "encoding": encoding,
            }, ["space", "name", "path"]),
            _spec("write_file", "Create a file. Existing files need if_match or overwrite.", {
                "space": _SPACE, "name": _NAME, "path": _PATH,
                "content": {"type": "string"}, "encoding": encoding,
                "if_match": _MATCH, "overwrite": {"type": "boolean"},
            }, ["space", "name", "path", "content"]),
            _spec("edit_file", "Replace one exact occurrence of old_text in a file.", {
                "space": _SPACE, "name": _NAME, "path": _PATH,
                "old_text": {"type": "string"}, "new_text": {"type": "string"}, "if_match": _MATCH,
            }, ["space", "name", "path", "old_text", "new_text"]),
            _spec("copy_file", "Copy a file within the caller's own folders.", {
                "space": _SPACE, "name": _NAME, "src": _PATH, "dst": _PATH,
                "dst_space": _SPACE, "dst_name": _NAME, "overwrite": {"type": "boolean"},
            }, ["space", "name", "src", "dst"]),
            _spec("delete_file", "Delete a file. There is no undo.", {
                "space": _SPACE, "name": _NAME, "path": _PATH, "if_match": _MATCH,
            }, ["space", "name", "path"]),
        ]

    def check(self, settings) -> List[CheckResult]:
        return check_files(os.environ)
