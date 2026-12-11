import logging

from dynamic_mcp.addon import AddonInfo, CheckResult
from dynamic_mcp.mongodb_client import MongoDBClient
from dynamic_mcp.server import ToolModule

from . import lane_state
from .lanes import register_lane_tools

logger = logging.getLogger("dynamic_mcp_swarm")


class SwarmModule(ToolModule):
    info = AddonInfo(
        name="swarm",
        version="0.1.0",
        contract_version=1,
        summary="Coordinate lanes of coding agents through memory records and a scoped MongoDB collection.",
        requires=("memory",),
    )

    def __init__(self):
        super().__init__()
        # A connection of its own, not the shared host client: this lets the collection's
        # credentials be scoped in Atlas to swarm_lane_state (and later swarm_inbox,
        # swarm_events) only, independent of the host's own role. Same database as the
        # host's mcp_config_db by default (decision 6b1c64f1d9cf8007d96d7473): new
        # collections, not a new database.
        self.db = None

    def register_tools(self):
        register_lane_tools(self)
        # heartbeat, complete and fail (which check the claim's attempt number) come next.

    async def startup(self) -> None:
        self.db = MongoDBClient(self.server.settings)
        await self.db.ensure_connection()
        await lane_state.ensure_indexes(self.db.get_collection(lane_state.COLLECTION))

    def lane_state_collection(self):
        if self.db is None:
            raise RuntimeError("swarm module has not started up yet; no MongoDB connection.")
        return self.db.get_collection(lane_state.COLLECTION)

    def check(self, settings) -> list:
        try:
            db = MongoDBClient(settings)
            db.sync_connect_to_mongodb()
            db.get_collection(lane_state.COLLECTION).find_one({})
            return [CheckResult("swarm", "PASS", f"connected; collection '{lane_state.COLLECTION}' reachable")]
        except Exception as error:
            return [CheckResult("swarm", "FAIL", f"could not reach {lane_state.COLLECTION}: {error}")]
