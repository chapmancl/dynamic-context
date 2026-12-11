from dynamic_mcp.addon import AddonInfo
from dynamic_mcp.server import ToolModule


class SwarmModule(ToolModule):
    info = AddonInfo(
        name="swarm",
        version="0.1.0",
        contract_version=1,
        summary="Coordinate lanes of coding agents through memory records.",
        requires=("memory",),
    )

    def register_tools(self):
        # No tools yet. The lane and claim tools are added on top of the memory module.
        pass
