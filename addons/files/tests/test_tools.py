import asyncio
import base64
import hashlib
import unittest

from dynamic_mcp.addon import Caller
from dynamic_mcp_files.store import Conflict, ListPage, NotFound, ObjectInfo
from dynamic_mcp_files.tools import Files, FilesSettings, check_files

ALICE = Caller(agent_key="key-alice", agent_name="alice", scopes=("read", "write"))
READER = Caller(agent_key="key-reader", agent_name="reader", scopes=("read",))


class FakeStore:
    """In-memory FileStore that enforces the same conditions as S3."""

    def __init__(self, rules=None):
        self.objects = {}
        self.calls = []
        self.rules = [] if rules is None else rules

    @staticmethod
    def _etag(body):
        return '"%s"' % hashlib.md5(body).hexdigest()

    def _info(self, key):
        body, etag = self.objects[key]
        return ObjectInfo(key, len(body), etag, "2026-01-01T00:00:00+00:00", None)

    def list(self, prefix, limit, continuation):
        self.calls.append(("list", prefix))
        files, folders = [], set()
        for key in sorted(k for k in self.objects if k.startswith(prefix)):
            rest = key[len(prefix):]
            if "/" in rest:
                folders.add(prefix + rest.split("/")[0] + "/")
            else:
                files.append(self._info(key))
        return ListPage(files=files[:limit], folders=sorted(folders), next=None)

    def head(self, key):
        self.calls.append(("head", key))
        if key not in self.objects:
            raise NotFound(key)
        return self._info(key)

    def get(self, key, byte_range=None):
        self.calls.append(("get", key))
        if key not in self.objects:
            raise NotFound(key)
        body, _ = self.objects[key]
        if byte_range is not None:
            start, end = byte_range
            body = body[start:end + 1]
        return body, self._info(key)

    def put(self, key, body, *, if_match=None, if_none_match=False, content_type=None):
        self.calls.append(("put", key, if_match, if_none_match))
        exists = key in self.objects
        if if_none_match and exists:
            raise Conflict(self.objects[key][1])
        if if_match is not None:
            if not exists:
                raise NotFound(key)
            if self.objects[key][1] != if_match:
                raise Conflict(self.objects[key][1])
        etag = self._etag(body)
        self.objects[key] = (body, etag)
        return ObjectInfo(key, len(body), etag)

    def delete(self, key, *, if_match=None):
        self.calls.append(("delete", key, if_match))
        if key not in self.objects:
            raise NotFound(key)
        if if_match is not None and self.objects[key][1] != if_match:
            raise Conflict(self.objects[key][1])
        del self.objects[key]

    def check_bucket(self, prefix):
        pass

    def lifecycle_rules(self):
        return self.rules


def settings(**overrides):
    values = dict(bucket="bucket", prefix="", expire_days=30, max_read=16, max_edit=64)
    values.update(overrides)
    return FilesSettings(**values)


class FilesToolTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.files = Files(self.store, settings())

    def run_async(self, coro):
        return asyncio.run(coro)

    def write(self, path, content, **kwargs):
        return self.run_async(self.files.write_file(ALICE, "workspace", "proj", path, content, **kwargs))

    def read(self, path, **kwargs):
        return self.run_async(self.files.read_file(ALICE, "workspace", "proj", path, **kwargs))

    def test_round_trip_and_line_range(self):
        result = self.write("a.txt", "a\nb\nc\n")
        self.assertTrue(result["created"])
        read = self.read("a.txt")
        self.assertEqual(read["text"], "a\nb\nc\n")
        self.assertEqual(read["lines"], 3)
        self.assertFalse(read["truncated"])
        self.assertEqual(self.read("a.txt", start_line=2, end_line=3)["text"], "b\nc\n")

    def test_keys_are_owner_scoped(self):
        self.write("a.txt", "x")
        self.assertIn("workspaces/alice/proj/a.txt", self.store.objects)

    def test_root_prefix_is_applied(self):
        files = Files(FakeStore(), settings(prefix="pfx/"))
        asyncio.run(files.write_file(ALICE, "session", "s1", "n.txt", "x"))
        self.assertIn("pfx/sessions/alice/s1/n.txt", files.store.objects)

    def test_write_existing_needs_condition(self):
        self.write("a.txt", "one")
        with self.assertRaises(Conflict) as caught:
            self.write("a.txt", "two")
        self.assertEqual(caught.exception.current_etag, self.store.objects["workspaces/alice/proj/a.txt"][1])
        self.write("a.txt", "two", overwrite=True)
        self.assertEqual(self.read("a.txt")["text"], "two")

    def test_write_if_match(self):
        etag = self.write("a.txt", "one")["etag"]
        with self.assertRaises(Conflict):
            self.write("a.txt", "two", if_match='"stale"')
        self.assertEqual(self.write("a.txt", "two", if_match=etag)["created"], False)

    def test_truncation_and_byte_range(self):
        self.write("long.txt", "x" * 40)
        read = self.read("long.txt")
        self.assertTrue(read["truncated"])
        self.assertLessEqual(len(read["text"].encode("utf-8")), 16)
        ranged = self.read("long.txt", offset=2, length=3)
        self.assertEqual(ranged["text"], "xxx")
        self.assertTrue(ranged["truncated"])

    def test_binary_needs_base64(self):
        raw = b"\xff\xfe\x00"
        self.write("b.bin", base64.b64encode(raw).decode(), encoding="base64")
        with self.assertRaises(ValueError) as caught:
            self.read("b.bin")
        self.assertIn("binary", str(caught.exception))
        read = self.read("b.bin", encoding="base64")
        self.assertEqual(base64.b64decode(read["text"]), raw)

    def test_bad_base64_refused(self):
        with self.assertRaises(ValueError):
            self.write("b.bin", "%%%", encoding="base64")

    def test_max_edit_refused(self):
        with self.assertRaises(ValueError) as caught:
            self.write("big.txt", "x" * 100)
        self.assertIn("FILES_MAX_EDIT_BYTES", str(caught.exception))

    def test_edit_requires_exactly_one_match(self):
        self.write("e.txt", "alpha beta alpha")
        with self.assertRaises(ValueError) as many:
            self.run_async(self.files.edit_file(ALICE, "workspace", "proj", "e.txt", "alpha", "x"))
        self.assertIn("2 places", str(many.exception))
        with self.assertRaises(ValueError):
            self.run_async(self.files.edit_file(ALICE, "workspace", "proj", "e.txt", "gamma", "x"))
        self.run_async(self.files.edit_file(ALICE, "workspace", "proj", "e.txt", "beta", "BETA"))
        self.assertEqual(self.read("e.txt")["text"], "alpha BETA alpha")

    def test_edit_sends_if_match_and_detects_conflict(self):
        self.write("e.txt", "one two")
        with self.assertRaises(Conflict):
            self.run_async(self.files.edit_file(ALICE, "workspace", "proj", "e.txt", "one", "1",
                                                if_match='"stale"'))
        self.store.calls.clear()
        self.run_async(self.files.edit_file(ALICE, "workspace", "proj", "e.txt", "one", "1"))
        puts = [c for c in self.store.calls if c[0] == "put"]
        self.assertEqual(len(puts), 1)
        self.assertIsNotNone(puts[0][2])

    def test_copy_within_and_across_folders(self):
        self.write("a.txt", "data")
        self.run_async(self.files.copy_file(ALICE, "workspace", "proj", "a.txt", "b.txt"))
        self.assertEqual(self.read("b.txt")["text"], "data")
        self.run_async(self.files.copy_file(ALICE, "workspace", "proj", "a.txt", "c.txt",
                                            dst_space="session", dst_name="s1"))
        self.assertIn("sessions/alice/s1/c.txt", self.store.objects)
        with self.assertRaises(Conflict):
            self.run_async(self.files.copy_file(ALICE, "workspace", "proj", "a.txt", "b.txt"))
        self.run_async(self.files.copy_file(ALICE, "workspace", "proj", "a.txt", "b.txt", overwrite=True))

    def test_delete_and_conditions(self):
        etag = self.write("d.txt", "bye")["etag"]
        with self.assertRaises(Conflict):
            self.run_async(self.files.delete_file(ALICE, "workspace", "proj", "d.txt", if_match='"stale"'))
        self.run_async(self.files.delete_file(ALICE, "workspace", "proj", "d.txt", if_match=etag))
        with self.assertRaises(NotFound):
            self.run_async(self.files.file_info(ALICE, "workspace", "proj", "d.txt"))

    def test_list_returns_relative_paths(self):
        self.write("top.txt", "1")
        self.write("docs/inner.txt", "2")
        page = self.run_async(self.files.list_files(ALICE, "workspace", "proj"))
        self.assertEqual([f["path"] for f in page["files"]], ["top.txt"])
        self.assertEqual(page["folders"], ["docs/"])

    def test_scope_refused_before_store_call(self):
        with self.assertRaises(PermissionError):
            self.run_async(self.files.write_file(READER, "workspace", "proj", "a.txt", "x"))
        self.assertEqual(self.store.calls, [])

    def test_path_refused_before_store_call(self):
        with self.assertRaises(ValueError):
            self.write("../bob/x.txt", "x")
        self.assertEqual(self.store.calls, [])

    def test_audit_line_has_no_content(self):
        with self.assertLogs("dynamic_mcp_files", level="INFO") as logs:
            self.write("secret.txt", "TOP-SECRET-VALUE")
        line = logs.output[0]
        self.assertIn("op=write", line)
        self.assertIn("owner=alice", line)
        self.assertIn("path=secret.txt", line)
        self.assertNotIn("TOP-SECRET-VALUE", line)


class CheckFilesTests(unittest.TestCase):
    def store_factory(self, store):
        return lambda bucket: store

    def test_missing_root_fails(self):
        results = check_files({})
        self.assertEqual(results[0].status, "FAIL")

    def test_pass_with_matching_rule(self):
        store = FakeStore(rules=[{"Status": "Enabled", "Filter": {"Prefix": ""}, "Expiration": {"Days": 30}}])
        results = check_files({"FILES_ROOT": "s3://bucket"}, make_store=self.store_factory(store))
        self.assertEqual([r.status for r in results], ["PASS", "PASS", "PASS"])

    def test_warn_without_rule(self):
        results = check_files({"FILES_ROOT": "s3://bucket"}, make_store=self.store_factory(FakeStore()))
        self.assertEqual(results[-1].status, "WARN")

    def test_warn_when_rule_expires_later_than_setting(self):
        store = FakeStore(rules=[{"Status": "Enabled", "Prefix": "", "Expiration": {"Days": 90}}])
        results = check_files({"FILES_ROOT": "s3://bucket"}, make_store=self.store_factory(store))
        self.assertEqual(results[-1].status, "WARN")

    def test_check_lists_under_the_root_prefix(self):
        seen = []

        class Recording(FakeStore):
            def check_bucket(self, prefix):
                seen.append(prefix)

        check_files({"FILES_ROOT": "s3://bucket/team/files"}, make_store=self.store_factory(Recording()))
        self.assertEqual(seen, ["team/files/"])

    def test_fail_when_bucket_unreachable(self):
        class Broken(FakeStore):
            def check_bucket(self, prefix):
                raise RuntimeError("403 forbidden")

        results = check_files({"FILES_ROOT": "s3://bucket"}, make_store=self.store_factory(Broken()))
        self.assertEqual(results[-1].status, "FAIL")


if __name__ == "__main__":
    unittest.main()
