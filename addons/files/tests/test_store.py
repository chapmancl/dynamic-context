import datetime
import io
import unittest

import boto3
from botocore.response import StreamingBody
from botocore.stub import Stubber
from dynamic_mcp_files.store import Conflict, NotFound, S3Store

BUCKET = "bucket"
MODIFIED = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)


def make_store():
    client = boto3.client("s3", region_name="us-east-1",
                          aws_access_key_id="test", aws_secret_access_key="test")
    return S3Store(BUCKET, client=client), Stubber(client)


class StoreTests(unittest.TestCase):
    def test_put_if_none_match(self):
        store, stub = make_store()
        stub.add_response("put_object", {"ETag": '"e1"'},
                          {"Bucket": BUCKET, "Key": "k", "Body": b"hi", "IfNoneMatch": "*"})
        with stub:
            info = store.put("k", b"hi", if_none_match=True)
        self.assertEqual(info.etag, '"e1"')
        stub.assert_no_pending_responses()

    def test_put_if_match(self):
        store, stub = make_store()
        stub.add_response("put_object", {"ETag": '"e2"'},
                          {"Bucket": BUCKET, "Key": "k", "Body": b"hi", "IfMatch": '"e1"'})
        with stub:
            info = store.put("k", b"hi", if_match='"e1"')
        self.assertEqual(info.etag, '"e2"')

    def test_put_412_becomes_conflict_with_current_etag(self):
        store, stub = make_store()
        stub.add_client_error("put_object", service_error_code="PreconditionFailed",
                              http_status_code=412,
                              expected_params={"Bucket": BUCKET, "Key": "k", "Body": b"hi", "IfMatch": '"old"'})
        stub.add_response("head_object", {"ETag": '"cur"', "ContentLength": 2, "LastModified": MODIFIED},
                          {"Bucket": BUCKET, "Key": "k"})
        with stub:
            with self.assertRaises(Conflict) as caught:
                store.put("k", b"hi", if_match='"old"')
        self.assertEqual(caught.exception.current_etag, '"cur"')

    def test_delete_with_if_match(self):
        store, stub = make_store()
        stub.add_response("delete_object", {}, {"Bucket": BUCKET, "Key": "k", "IfMatch": '"e1"'})
        with stub:
            store.delete("k", if_match='"e1"')
        stub.assert_no_pending_responses()

    def test_head_404_becomes_not_found(self):
        store, stub = make_store()
        stub.add_client_error("head_object", service_error_code="404", http_status_code=404,
                              expected_params={"Bucket": BUCKET, "Key": "missing"})
        with stub:
            with self.assertRaises(NotFound):
                store.head("missing")

    def test_get_with_range(self):
        store, stub = make_store()
        stub.add_response("get_object",
                          {"Body": StreamingBody(io.BytesIO(b"abcd"), 4), "ETag": '"e"',
                           "ContentLength": 4, "LastModified": MODIFIED},
                          {"Bucket": BUCKET, "Key": "k", "Range": "bytes=0-3"})
        with stub:
            body, info = store.get("k", (0, 3))
        self.assertEqual(body, b"abcd")
        self.assertEqual(info.etag, '"e"')

    def test_list_maps_files_and_folders(self):
        store, stub = make_store()
        stub.add_response("list_objects_v2", {
            "Contents": [{"Key": "base/a.txt", "Size": 3, "ETag": '"x"', "LastModified": MODIFIED}],
            "CommonPrefixes": [{"Prefix": "base/sub/"}],
            "NextContinuationToken": "tok",
        }, {"Bucket": BUCKET, "Prefix": "base/", "Delimiter": "/", "MaxKeys": 5})
        with stub:
            page = store.list("base/", 5, None)
        self.assertEqual([f.key for f in page.files], ["base/a.txt"])
        self.assertEqual(page.files[0].size, 3)
        self.assertEqual(page.folders, ["base/sub/"])
        self.assertEqual(page.next, "tok")

    def test_check_bucket_lists_one_key_under_the_prefix(self):
        store, stub = make_store()
        stub.add_response("list_objects_v2", {}, {"Bucket": BUCKET, "Prefix": "base/", "MaxKeys": 1})
        with stub:
            store.check_bucket("base/")
        stub.assert_no_pending_responses()

    def test_lifecycle_missing_is_empty(self):
        store, stub = make_store()
        stub.add_client_error("get_bucket_lifecycle_configuration",
                              service_error_code="NoSuchLifecycleConfiguration", http_status_code=404)
        with stub:
            self.assertEqual(store.lifecycle_rules(), [])


if __name__ == "__main__":
    unittest.main()
