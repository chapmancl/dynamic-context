"""dynamic-mcp check: confirm that the settings, credentials and a running host work.

Every line reads PASS, WARN or FAIL. Secret values are never printed: known secrets, tokens and
AWS account ids are replaced before anything is written.
"""

import argparse
import asyncio
import json
import os
import re
from typing import Any, Callable, Dict, Optional

SECRET_VARIABLES = ("MONGO_PASSWORD", "VOYAGE_API_KEY", "LLM_PROVIDER_API_KEY", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
STALE_VARIABLES = ("SETTINGS_MODULE", "CLOUD_PROVIDER", "VOYAGE_AI_KEY", "AZURE_KEY_VAULT_URL")
SAMPLE_DATABASES = ("sample_airbnb", "sample_mflix", "sample_geospatial")
VECTOR_DIMENSIONS = 1024


class Warn(Exception):
    """A finding that does not stop the host from working."""


class Checker:
    def __init__(self, out: Callable[[str], None] = print):
        self.out = out
        self.secrets = {os.environ[name] for name in SECRET_VARIABLES if os.getenv(name)}
        self.counts = {"PASS": 0, "WARN": 0, "FAIL": 0}

    def scrub(self, text: Any) -> str:
        text = str(text)
        for secret in sorted(self.secrets, key=len, reverse=True):
            if len(secret) >= 4:
                text = text.replace(secret, "***")
        text = re.sub(r"eyJ[\w-]+\.[\w-]+\.[\w-]+", "<token>", text)
        return re.sub(r"\b\d{12}\b", "<account>", text)[:500]

    def record(self, outcome: str, name: str, detail: Any) -> None:
        self.counts[outcome] += 1
        self.out(f"{outcome} {name}: {self.scrub(detail)}")

    def run(self, name: str, check: Callable[[], Any]) -> bool:
        try:
            outcome, detail = "PASS", check()
        except Warn as finding:
            outcome, detail = "WARN", finding
        except Exception as error:
            outcome, detail = "FAIL", f"{type(error).__name__}: {error}"
        self.record(outcome, name, detail)
        return outcome != "FAIL"

    def summary(self) -> int:
        self.out("CHECKS " + ", ".join(f"{count} {outcome.lower()}" for outcome, count in self.counts.items()))
        return 1 if self.counts["FAIL"] else 0


def _store_name(ref: str) -> str:
    from .secret_stores import STORES

    return next(name for name, matches, _read in STORES if matches(ref))


def check_settings(settings) -> Dict[str, Any]:
    from .converse_providers import PROVIDERS

    url = os.getenv("MONGO_URL") or ""
    if url.startswith("mongodb://"):
        if "@" in url:
            raise ValueError("MONGO_URL must not contain credentials: set MONGO_USERNAME and MONGO_PASSWORD")
    elif any(mark in url for mark in ("://", "@", "/", "?")):
        raise ValueError(
            "MONGO_URL must be the cluster host only, for example cluster0.abcde.mongodb.net, "
            "or a mongodb:// URL such as mongodb://dellkvm:27017/?replicaSet=rs0"
        )
    if settings.MONGO_AUTH not in ("password", "aws"):
        raise ValueError(f"MONGO_AUTH must be password or aws, not '{settings.MONGO_AUTH}'")
    if settings.LLM_PROVIDER.lower() not in PROVIDERS:
        raise ValueError(f"LLM_PROVIDER must be one of {sorted(PROVIDERS)}, not '{settings.LLM_PROVIDER}'")
    summary = {
        "MONGO_URL": url or "(from the MONGO_CREDS secret)",
        "MONGO_AUTH": settings.MONGO_AUTH,
        "MONGO_CREDS": _store_name(settings.mongo_creds) if settings.mongo_creds else "unset",
        "LLM_PROVIDER": settings.LLM_PROVIDER,
        "LLM_MODEL_ID": settings.LLM_MODEL_ID,
        "EMBEDDING_MODEL_ID": settings.EMBEDDING_MODEL_ID,
        "MCP_MODULES": os.getenv("MCP_MODULES") or "query,memory,agent",
        "MCP_TOOL_NAME": settings.TOOL_NAME or "(unset)",
    }
    stale = [name for name in STALE_VARIABLES if os.getenv(name)]
    if stale:
        raise Warn(f"{summary}; no longer read, remove them: {stale}")
    return summary


def needs_aws(settings) -> bool:
    return (
        settings.MONGO_AUTH == "aws"
        or settings.LLM_PROVIDER.lower() == "bedrock"
        or not settings.EMBEDDING_MODEL_ID.startswith("voyage-")
        or (bool(settings.mongo_creds) and _store_name(settings.mongo_creds) == "aws")
    )


def module_checks(checker: Checker, settings) -> None:
    """Each enabled module must pass the addon contract; then its own checks run."""
    from .addon import resolve_module_class, validate_addon
    from .server.app import DEFAULT_MODULES

    names = [name.strip() for name in (os.getenv("MCP_MODULES") or DEFAULT_MODULES).split(",") if name.strip()]
    for name in names:
        found: Dict[str, Any] = {}

        def load(name=name):
            module_cls = resolve_module_class(name)
            info = validate_addon(module_cls, name)
            for setting in info.settings:
                if setting.secret and os.getenv(setting.name):
                    checker.secrets.add(os.environ[setting.name])
            found["results"] = module_cls().check(settings)
            return f"{info.name} {info.version}, contract {info.contract_version}"

        if not checker.run(f"module {name}", load):
            continue
        for result in found["results"]:
            checker.record(result.status, f"{name} {result.name}", result.detail)


def check_aws(settings) -> Dict[str, str]:
    try:
        import boto3
    except ImportError as error:
        from .extras import missing_extra_error

        raise missing_extra_error("These settings", "aws") from error
    session = boto3.Session()
    credentials = session.get_credentials()
    if credentials is None:
        raise RuntimeError(
            "no AWS credentials: set the AWS_* variables, a profile or SSO session (aws sso login), or a pod role"
        )
    arn = session.client("sts", region_name=settings.aws_region).get_caller_identity()["Arn"]
    return {"source": credentials.method, "identity": arn.split(":", 5)[-1]}


def check_secret(checker: Checker, settings) -> Dict[str, Any]:
    from .secret_stores import load_secret

    stored = load_secret(settings.mongo_creds, settings)
    checker.secrets |= {str(value) for value in stored.values() if value}
    return {"store": _store_name(settings.mongo_creds), "fields": sorted(key for key, value in stored.items() if value)}


def check_mongodb(checker: Checker, settings) -> Dict[str, Any]:
    from .mongodb_client import MongoDBClient

    credentials = settings.get_mongo_credentials()
    checker.secrets |= {value for value in (credentials.get("password"),) if value}
    client = MongoDBClient(settings)
    client.sync_connect_to_mongodb()
    status = client.client.admin.command("connectionStatus")
    users = [user["user"].split(":", 5)[-1] for user in status["authInfo"]["authenticatedUsers"]]
    names = set(client.client.list_database_names())
    result: Dict[str, Any] = {"signed in as": users}
    notes = []
    if settings.mcp_config_db not in names:
        notes.append(f"database {settings.mcp_config_db} not created yet: run dynamic-mcp setup")
    elif settings.TOOL_NAME:
        domain = client.client[settings.mcp_config_db][settings.mcp_config_col].find_one(
            {"Name": settings.TOOL_NAME}, {"active": 1},
        )
        if domain is None:
            notes.append(f"no tool config named '{settings.TOOL_NAME}': run dynamic-mcp setup --load-tools, or add yours")
    query_enabled = "query" in (os.getenv("MCP_MODULES") or "query,memory,agent").split(",")
    missing = [name for name in SAMPLE_DATABASES if name not in names]
    if missing and query_enabled:
        notes.append(f"sample databases missing {missing}: the seeded tool domains need the Atlas sample dataset")
    if notes:
        raise Warn(f"connected {result}; " + "; ".join(notes))
    return result


def check_embedding(settings) -> Dict[str, Any]:
    from .embeddings import EmbeddingClient

    result = asyncio.run(EmbeddingClient(settings).generate_embedding("dynamic-mcp check", is_query=False))
    dimensions = len(result["vector"])
    if dimensions != VECTOR_DIMENSIONS:
        raise ValueError(
            f"{result['embedding_model']} returns {dimensions} dimensions; the vector indexes use {VECTOR_DIMENSIONS}"
        )
    return {"model": result["embedding_model"], "dimensions": dimensions}


def check_model(settings) -> Dict[str, str]:
    from .bedrock_client import ServerBedrockClient

    if settings.LLM_PROVIDER.lower() == "none":
        raise Warn("no LLM configured (LLM_PROVIDER=none): memory reflect is unavailable; embeddings and rerank still run")

    reply = asyncio.run(ServerBedrockClient(settings).converse_text("Reply with the single word OK."))
    if not reply.strip():
        raise RuntimeError(f"{settings.LLM_MODEL_ID} returned no text")
    return {"provider": settings.LLM_PROVIDER, "model": settings.LLM_MODEL_ID, "reply": reply.strip()[:40]}


def check_token_service(url: str) -> Dict[str, str]:
    """The verify URL of a detached host must answer 401 to a request with no token."""
    import httpx

    status = httpx.post(url, timeout=5).status_code
    if status != 401:
        raise RuntimeError(f"{url} answered HTTP {status} to a request with no token; expected 401")
    return {"url": url, "without a token": "401"}


def local_checks(checker: Checker, model: bool = True) -> None:
    from .settings import load_settings

    settings = load_settings()
    if not checker.run("settings", lambda: check_settings(settings)):
        return
    module_checks(checker, settings)
    auth_url = os.getenv("MCP_AUTH_URL", "").strip()
    if auth_url:
        # An addon-only host checks tokens through another host and has no database or model.
        for name in ("aws credentials", "secret store", "mongodb", "embedding model", "model provider"):
            checker.record("WARN", name, "skipped: MCP_AUTH_URL is set, so this host has no database, embedding or model client")
        checker.run("token check", lambda: check_token_service(auth_url))
        return
    if needs_aws(settings):
        checker.run("aws credentials", lambda: check_aws(settings))
    if settings.mongo_creds:
        checker.run("secret store", lambda: check_secret(checker, settings))
    checker.run("mongodb", lambda: check_mongodb(checker, settings))
    checker.run("embedding model", lambda: check_embedding(settings))
    if model:
        checker.run("model provider", lambda: check_model(settings))


async def _mcp_call(base: str, mount: str, tool: str, arguments: dict, token: str) -> Any:
    import fastmcp

    servers = {mount: {"url": f"{base}/{mount}/mcp", "transport": "http", "headers": {"Authorization": f"Bearer {token}"}}}
    async with fastmcp.Client({"mcpServers": servers}, timeout=120) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    text = result.content[0].text if result.content else ""
    if result.is_error:
        raise RuntimeError(text)
    return json.loads(text) if text[:1] in "{[" else text


def host_checks(checker: Checker, base: str, token: str, strategy: Optional[str] = None,
                context: Optional[dict] = None, domain: Optional[str] = None) -> None:
    import httpx

    base = base.rstrip("/")
    headers = {"Authorization": f"Bearer {token}"}
    checker.secrets.add(token)
    state: Dict[str, Any] = {}

    def health():
        reply = httpx.get(f"{base}/health", timeout=15).json()
        if reply.get("status") != "healthy":
            raise RuntimeError(reply)
        return {key: reply.get(key) for key in ("status", "connected", "version", "llm_provider")}

    def token_check():
        reply = httpx.get(f"{base}/tools_config", headers=headers, timeout=30)
        if reply.status_code == 401:
            raise PermissionError("the host refused the token")
        reply.raise_for_status()
        state["domain"] = domain or reply.json().get("tool_name")
        return reply.json().get("available_tools")

    def mounted(mount: str) -> bool:
        return bool(mount) and httpx.get(f"{base}/{mount}/llm_tools", headers=headers, timeout=30).status_code == 200

    def need_domain() -> str:
        name = state.get("domain")
        if not mounted(name):
            # Behind a load balancer, /tools_config may come from a pod without a domain.
            raise Warn(f"data domain {name!r} is not mounted here; name one with --domain" if name
                       else "no data domain is mounted on this host; name one with --domain")
        return name

    def memory():
        if not mounted("memory"):
            raise Warn("the memory module is not mounted on this host")
        found = asyncio.run(_mcp_call(base, "memory", "strategy_recall", {"limit": 1}, token))
        if not found.get("count"):
            raise Warn("no strategies stored yet: run dynamic-mcp setup --load-memory")
        return {"strategy_recall": found["strategies"][0].get("strategy_key")}

    def domain_check():
        name = need_domain()
        info = asyncio.run(_mcp_call(base, name, "get_collection_info", {}, token))
        return {"domain": name, "get_collection_info": "ok" if info else "empty"}

    def strategy_run():
        name = need_domain()
        reply = httpx.post(
            f"{base}/{name}/prompt/{strategy}", headers=headers, timeout=120,
            json={"context": context or {"question": "dynamic-mcp check"}},
        )
        body = reply.json()
        if reply.status_code == 202:
            return {"status": "running in the background; the result is saved to llm_history"}
        if reply.status_code != 200:
            raise RuntimeError(f"HTTP {reply.status_code}: {body.get('error') or body}")
        return {"status": body.get("status"), "answer": (body.get("response_text") or "")[:200]}

    if not checker.run("host health", health) or not checker.run("token", token_check):
        return
    checker.run("memory", memory)
    checker.run("data domain", domain_check)
    if strategy:
        checker.run(f"strategy run {strategy}", strategy_run)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--host", help="Check a running host at this URL instead of the local settings")
    parser.add_argument("--token-file", help="File holding the agent token for --host (or set MCP_TOKEN)")
    parser.add_argument("--domain", help="With --host: the data domain to check, when the host's own config names none")
    parser.add_argument("--strategy", help="With --host: also run this strategy key through the data domain")
    parser.add_argument("--context", help="With --strategy: JSON context for the run")
    parser.add_argument("--no-model", action="store_true", help="Skip the model call (it costs a few tokens)")


def run(args: argparse.Namespace, out: Callable[[str], None] = print) -> int:
    checker = Checker(out)
    if args.host:
        token = ""
        if args.token_file:
            with open(args.token_file, encoding="utf-8") as handle:
                token = handle.read().strip()
        token = token or os.getenv("MCP_TOKEN", "").strip()
        if not token:
            def missing():
                raise ValueError("pass --token-file or set MCP_TOKEN")

            checker.run("token", missing)
        else:
            host_checks(checker, args.host, token, args.strategy,
                        json.loads(args.context) if args.context else None, getattr(args, "domain", None))
    else:
        local_checks(checker, model=not args.no_model)
    return checker.summary()
