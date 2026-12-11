import unittest

from dynamic_mcp.testing import check_addon
from dynamic_mcp_swarm.module import SwarmModule


class SwarmContractTests(unittest.TestCase):
    def test_swarm_passes_the_addon_contract(self):
        self.assertEqual(check_addon(SwarmModule).name, "swarm")


if __name__ == "__main__":
    unittest.main()
