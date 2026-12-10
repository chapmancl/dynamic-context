"""How the MongoDB connection string is built for each MONGO_AUTH mode."""

import unittest
from types import SimpleNamespace

from dynamic_mcp.mongodb_client import MongoDBClient

HOST = "cluster0.abcde.mongodb.net"


def client(auth=None, username="user", password="p@ss:word/1"):
    settings = SimpleNamespace(
        mcp_config_db="cfg", mcp_config_col="tools",
        get_mongo_credentials=lambda: {"username": username, "password": password, "mongoUrl": HOST},
        mongo_url=lambda: HOST,
    )
    if auth is not None:
        settings.MONGO_AUTH = auth
    return MongoDBClient(settings)


class ConnectionStringTests(unittest.TestCase):
    def test_aws_auth_names_the_iam_mechanism_and_carries_no_credentials(self):
        uri = client("aws").get_mongo_uri()
        self.assertEqual(uri, f"mongodb+srv://{HOST}/?authSource=%24external&authMechanism=MONGODB-AWS")
        self.assertNotIn("@", uri)

    def test_password_auth_escapes_the_credentials(self):
        self.assertEqual(client().get_mongo_uri(), f"mongodb+srv://user:p%40ss%3Aword%2F1@{HOST}/")
        self.assertEqual(client("password").get_mongo_uri(), f"mongodb+srv://user:p%40ss%3Aword%2F1@{HOST}/")

    def test_a_domain_config_url_replaces_the_settings_host(self):
        mongo = client("aws")
        mongo.db_url = "other.example.mongodb.net"
        self.assertTrue(mongo.get_mongo_uri().startswith("mongodb+srv://other.example.mongodb.net/?"))

    def test_password_auth_without_a_password_is_refused_without_naming_values(self):
        with self.assertRaisesRegex(ValueError, "^MONGO_AUTH=password needs a MongoDB username and password$"):
            client(password=None).get_mongo_uri()

    def test_an_unknown_auth_mode_is_refused(self):
        with self.assertRaisesRegex(ValueError, "Unsupported MONGO_AUTH 'kerberos'"):
            client("kerberos").get_mongo_uri()


if __name__ == "__main__":
    unittest.main()
