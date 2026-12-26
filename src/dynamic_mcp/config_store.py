"""Shared MCP config database access: agent identities and LLM conversation history."""

import datetime
import logging
from typing import Any, Dict, Optional

import jwt
import jwt.exceptions
from bson import ObjectId

from .mongodb_client import MongoDBClient

logger = logging.getLogger(__name__)


class ConfigStore:
    """Verifies agent tokens and records LLM conversations in the config database."""

    def __init__(self, settings):
        self.mongo_client = MongoDBClient(settings)

    def check_authorization(self, token: str):
        """Check if the provided token is valid"""
        allowed = False
        agent_rec = None
        try:
            header = jwt.get_unverified_header(token)
            api_key = header.get("api_key")

            self.mongo_client.sync_connect_to_mongodb()
            agent_coll = self.mongo_client.get_collection("agent_identities")
            agent_rec = agent_coll.find_one({"agent_key": api_key})
            if agent_rec:
                # you should hash.... do as I say not as I do.
                # store the hash private key in secrets manager, then implement hash.
                # I think most will come in through a token service which makes this moot.
                # trying to keep the demo simple, so just verifying the token directly here.
                # in order to hash I would need a token generator service and I don't want to build that here.
                # https://fastapi.tiangolo.com/tutorial/security/simple-oauth2/#oauth2passwordrequestform
                pvk = agent_rec.get("pvk")
                decoded_payload = jwt.decode(token, pvk, algorithms=["HS256"])
                agent_name = decoded_payload.get("agent_name")
                # Revocation is authoritative only in the database record, never in the token.
                if agent_rec.get("revoked", False):
                    logger.warning(f"Agent {agent_name}:{api_key} is revoked.")
                    return (False, None)
                agent_rec.pop("pvk")  # remove sensitive info

                if agent_name == agent_rec.get("agent_name"):
                    logger.debug(f"Authorization successful for agent: {agent_name}")
                    allowed = True

        except jwt.exceptions.InvalidTokenError as je:
            logger.error(f"JWT decoding error: {je}")
            allowed = False
        except Exception as e:
            logger.error(f"Unexpected error during authorization check: {e}")
            allowed = False

        # A rejected token never gets the identity record back (it can still hold the key).
        return (allowed, agent_rec if allowed else None)

    def save_llm_conversation(
        self,
        conversation_data: Dict[str, Any],
        agent_id: str,
        tool_name: str,
        prompt_name: str,
        doc_id: Optional[str] = None,
    ) -> Optional[str]:
        """Insert or update an LLM conversation record in llm_history.

        If *doc_id* is None a new document is inserted and its string _id is
        returned.  If *doc_id* is provided the existing document is updated
        with ``$set`` and *doc_id* is returned unchanged.  Returns None on
        any failure.
        """
        try:
            if not self.mongo_client.sync_connect_to_mongodb():
                logger.error("MongoDB connection not established. Cannot save LLM conversation.")
                return None
            collection = self.mongo_client.get_collection("llm_history")
            if doc_id is not None:
                update_data = dict(conversation_data)
                update_data["updated_at"] = datetime.datetime.now().isoformat()
                collection.update_one(
                    {"_id": ObjectId(doc_id)},
                    {"$set": update_data},
                )
                logger.debug(f"LLM conversation updated for id: {doc_id}")
                return doc_id
            else:
                data = {
                    "agent_id": agent_id,
                    "tool_name": tool_name,
                    "prompt_name": prompt_name,
                    "timestamp": datetime.datetime.now().isoformat(),
                }
                data.update(conversation_data)
                result = collection.insert_one(data)
                inserted = str(result.inserted_id)
                logger.debug(f"LLM conversation saved with id: {inserted}")
                return inserted
        except Exception as e:
            logger.error(f"Failed to save LLM conversation: {e}")
            return None

    def master_instructions(self, memory_db: str) -> str:
        """The latest stored master_instructions strategy, or "" when none is stored."""
        self.mongo_client.sync_connect_to_mongodb()
        doc = self.mongo_client.client[memory_db]["memory_semantic"].find_one(
            {"strategy_key": "master_instructions"}, sort=[("version_seq", -1)], projection={"content": 1}
        )
        return ((doc or {}).get("content") or "").strip()
