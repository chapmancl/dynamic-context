import os
from typing import Dict, Optional

from .secret_stores import load_secret

_TRUE = {"1", "true", "yes", "on"}


def _bool(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() in _TRUE


def _read_instructions(path: str) -> str:
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


class Settings:
    def __init__(self):
        self.aws_region = os.getenv("AWS_REGION", "us-east-1")
        self.TOOL_NAME = os.getenv("MCP_TOOL_NAME", "")
        self.IS_LOCAL = _bool("IS_LOCAL", "false")
        # password: user and password in the connection string; aws: MongoDB IAM auth.
        self.MONGO_AUTH = os.getenv("MONGO_AUTH", "password").strip().lower()

        self.EMBEDDING_MODEL_ID = os.getenv("EMBEDDING_MODEL_ID", "voyage-4")
        self.QUERY_EMBEDDING_MODEL_ID = os.getenv(
            "QUERY_EMBEDDING_MODEL_ID",
            "voyage-4-lite" if self.EMBEDDING_MODEL_ID.startswith("voyage-") else self.EMBEDDING_MODEL_ID,
        )
        self.RERANK_MODEL_ID = os.getenv("RERANK_MODEL_ID", "rerank-2.5")

        self.mcp_config_db = os.getenv("MCP_CONFIG_DB", "mcp_config")
        self.mcp_config_col = os.getenv("MCP_CONFIG_COLLECTION", "mcp_tools")
        self.memory_db = os.getenv("MEMORY_DB", "mcp_config")

        self.LLM_MODEL_ID = os.getenv("LLM_MODEL_ID", "global.anthropic.claude-sonnet-4-6")
        self.LLM_MAX_ITERATIONS = int(os.getenv("LLM_MAX_ITERATIONS", "15"))
        self.LLM_PROVIDER = os.getenv("LLM_PROVIDER", "bedrock")
        self.LLM_ENDPOINT = os.getenv("LLM_ENDPOINT", "")
        self.LLM_PROVIDER_API_KEY = os.getenv("LLM_PROVIDER_API_KEY", "")

        self.ENABLE_CACHE_POINTS = _bool("ENABLE_CACHE_POINTS", "true")
        self.ENABLE_BEDROCK_CACHING = True

        self.CERTIFICATE_PATH = os.getenv("CERTIFICATE_PATH") or None
        # A secret in AWS Secrets Manager or Azure Key Vault; unset reads everything from the environment.
        self.mongo_creds = os.getenv("MONGO_CREDS", "").strip()
        self.agent_instructions = _read_instructions(os.getenv("AGENT_INSTRUCTIONS_FILE", ""))

        self._secret: Optional[Dict[str, Optional[str]]] = None

    def _load_secret(self) -> Dict[str, Optional[str]]:
        if self._secret is None:
            stored = load_secret(self.mongo_creds, self) if self.mongo_creds else {}
            # Environment variables override the stored values.
            secret = {
                "username": os.getenv("MONGO_USERNAME") or stored.get("username"),
                "password": os.getenv("MONGO_PASSWORD") or stored.get("password"),
                "uri": os.getenv("MONGO_URL") or stored.get("uri"),
                "voyageapikey": os.getenv("VOYAGE_API_KEY") or stored.get("voyageapikey"),
            }
            required = {"MONGO_URL": "uri"}
            if self.MONGO_AUTH != "aws":
                required = {"MONGO_USERNAME": "username", "MONGO_PASSWORD": "password", **required}
            missing = [name for name, field in required.items() if not secret[field]]
            if missing and self.mongo_creds:
                raise ValueError(f"Missing {', '.join(missing)}: set the variable or its field in the MONGO_CREDS secret")
            if missing:
                raise ValueError(f"Missing environment variables: {', '.join(missing)}")
            self._secret = secret
        return self._secret

    def get_mongo_credentials(self) -> Dict[str, Optional[str]]:
        secret = self._load_secret()
        return {
            "username": secret["username"],
            "password": secret["password"],
            "mongoUrl": secret["uri"],
        }

    def mongo_url(self) -> str:
        return self.get_mongo_credentials()["mongoUrl"]

    def mongo_timeout(self) -> int:
        return int(os.getenv("MONGO_TIMEOUT_MS", "5000"))

    def mongo_voyage_apikey(self) -> Optional[str]:
        return os.getenv("VOYAGE_API_KEY") or self._load_secret().get("voyageapikey")


def load_settings() -> Settings:
    return Settings()
