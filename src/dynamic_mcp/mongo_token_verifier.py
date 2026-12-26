from fastmcp.server.auth import TokenVerifier
#from mcp.server.auth.provider import AccessToken
from fastmcp.server.dependencies import AccessToken
import logging
import jwt

from .identity import Identity

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class MongoTokenVerifier(TokenVerifier):
    """
    Verifies Bearer tokens for the MCP endpoints. The two modes are mutually exclusive:

    - strict=True  (MCP_AUTH_ENABLED=true):  every token is verified against the agent's
                   key in MongoDB agent_identities. Nothing else is accepted.
    - strict=False (MCP_AUTH_ENABLED=false): no signature or database check. Identity and
                   scopes are read from the token as sent. Only for a host behind a gateway
                   that has already validated the token (for example Cognito with API Gateway).
    """
    def __init__(self, identity_store, strict: bool = True):
        """identity_store is anything with check_authorization(token), e.g. a ConfigStore."""
        self.resource_server_url="https://www.mongodb.com/" # we need the value for the base class, but don't use it
        super().__init__(required_scopes=["read"])
        self.identity_store = identity_store
        self.strict = strict

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            if not self.strict:
                payload = jwt.decode(token, options={"verify_signature": False})
                # Prefer cognito:username for a human-readable identity; fall back to sub/client_id.
                agent_name = (
                    payload.get("cognito:username")
                    or payload.get("username")
                    or payload.get("client_id")
                    or payload.get("sub", "unknown")
                )
                raw_scope = payload.get("scope", "read llm:invoke")
                scopes = raw_scope.split() if isinstance(raw_scope, str) else list(raw_scope)
                logger.debug(f"Non-strict auth: identity resolved as '{agent_name}'")
                return AccessToken(
                    token=token,
                    client_id=agent_name,
                    scopes=scopes,
                    claims={"agent_name": agent_name},
                )

            (allowed, agent_rec) = self.identity_store.check_authorization(token)
            if allowed:
                scope = agent_rec.get("scope", ["read"])
                # The identity comes from the stored record only: the canonical name and the
                # aliases an administrator configured. Nothing in the token itself is trusted.
                identity = Identity.from_agent_record(agent_rec)
                return AccessToken(
                    token=token,
                    client_id=agent_rec["agent_key"],
                    scopes=scope,
                    claims={
                        "agent_name": identity.username,
                        "username": identity.username,
                        "aliases": list(identity.aliases),
                    },
                )
        except Exception as e:
            logger.error(f"Token validation error: {e}")
        return None
