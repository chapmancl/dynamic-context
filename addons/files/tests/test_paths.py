import unittest

from dynamic_mcp.addon import Caller
from dynamic_mcp_files.paths import (
    PathError,
    folder_base,
    object_key,
    owner_of,
    parse_root,
    validate_path,
    validate_prefix,
)

ALICE = Caller(agent_key="key-alice", agent_name="alice@example.com", scopes=("read", "write"))


class PathRules(unittest.TestCase):
    def test_accepts_relative_paths(self):
        for path in ["notes.md", "docs/a/b.txt", "a-b_c.d/e"]:
            with self.subTest(path=path):
                self.assertEqual(validate_path(path), path)

    def test_refuses_unsafe_paths(self):
        cases = ["", "../x", "a/../b", "/abs", "a\\b", "a//b", "a/", "a\x00b", "a\tb",
                 "bad name", "./x", ".", "..", "x" * 513, "a/" + "b" * 65]
        for path in cases:
            with self.subTest(path=path):
                with self.assertRaises(PathError):
                    validate_path(path)

    def test_prefix_forms(self):
        self.assertEqual(validate_prefix(""), "")
        self.assertEqual(validate_prefix("docs"), "docs/")
        self.assertEqual(validate_prefix("docs/"), "docs/")
        with self.assertRaises(PathError):
            validate_prefix("../x")

    def test_root_forms(self):
        self.assertEqual(parse_root("s3://bucket"), ("bucket", ""))
        self.assertEqual(parse_root("s3://bucket/"), ("bucket", ""))
        self.assertEqual(parse_root("s3://bucket/prefix"), ("bucket", "prefix/"))
        self.assertEqual(parse_root("s3://bucket/prefix/"), ("bucket", "prefix/"))
        self.assertEqual(parse_root("s3://bucket/a/b"), ("bucket", "a/b/"))

    def test_bad_roots_refused(self):
        for root in ["bucket", "s3://", "s3://Bad_Bucket", "s3://bucket/..", ""]:
            with self.subTest(root=root):
                with self.assertRaises(PathError):
                    parse_root(root)

    def test_folder_base_and_keys(self):
        self.assertEqual(folder_base("", ALICE, "workspace", "proj"),
                         "workspaces/alice@example.com/proj/")
        self.assertEqual(folder_base("pfx/", ALICE, "session", "s1"),
                         "pfx/sessions/alice@example.com/s1/")
        self.assertEqual(object_key("workspaces/alice@example.com/proj/", "a/b.txt"),
                         "workspaces/alice@example.com/proj/a/b.txt")

    def test_owner_cannot_escape_its_folder(self):
        odd = Caller(agent_key="k", agent_name="x/y z", scopes=("read",))
        self.assertEqual(owner_of(odd), "x%2Fy%20z")
        self.assertNotIn("/y", folder_base("", odd, "workspace", "p").split("/")[1])

    def test_bad_space_name_and_owner_refused(self):
        with self.assertRaises(PathError):
            folder_base("", ALICE, "bucket", "proj")
        with self.assertRaises(PathError):
            folder_base("", ALICE, "workspace", "a/b")
        with self.assertRaises(PathError):
            folder_base("", Caller(agent_key="k", agent_name="", scopes=()), "workspace", "p")


if __name__ == "__main__":
    unittest.main()
