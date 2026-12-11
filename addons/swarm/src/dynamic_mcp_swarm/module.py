from dynamic_mcp.addon import AddonInfo
from dynamic_mcp.server import ToolModule

from .lanes import register_lane_tools


class SwarmModule(ToolModule):
    info = AddonInfo(
        name="swarm",
        version="0.1.0",
        contract_version=1,
        summary="Coordinate lanes of coding agents through memory records.",
        requires=("memory",),
    )

    def register_tools(self):
        register_lane_tools(self)
        # swarm_claim (atomic first-claim-wins) is a later addition on top of these.
