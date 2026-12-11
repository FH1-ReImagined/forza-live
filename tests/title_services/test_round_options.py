"""The built-in rounds' car classes (issue #6): the Horizon World takes any class (-1, as
the game's own free roam preset), the Races playlist keeps its 255 for the class vote."""

import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

from forza_live.title_services import lsp


def classes(xml):
    root = ET.fromstring(xml)
    restriction = root.find("Buckets/Bucket/CarRestrictions")
    return (restriction.get("CarClassId"), root.get("MinRecommendedCarClass"),
            root.get("MaxRecommendedCarClass"))


class RoundOptionsTest(unittest.TestCase):
    def test_world_takes_any_class(self):
        xml = lsp.default_round_xml(lsp.WORLD_HOPPER, 0)
        self.assertEqual(classes(xml), ("-1", "-1", "-1"))
        self.assertEqual(ET.fromstring(xml).get("GameTypePreset"), "7")

    def test_shared_roam_rivals_are_opt_in_and_horizon_world_only(self):
        with patch.object(lsp, "WORLD_FREE_ROAM_RIVALS", 0):
            self.assertEqual(ET.fromstring(lsp.default_round_xml(3, 0)).get("MaxAIPlayers"), "0")
        for count in (2, 4):
            with patch.object(lsp, "WORLD_FREE_ROAM_RIVALS", count):
                for hopper, expected in ((lsp.WORLD_HOPPER, str(count)), (lsp.COOP_HOPPER, "0"), (1, "0")):
                    xml = lsp.default_round_xml(hopper, 0)
                    options = ET.fromstring(xml)
                    self.assertEqual(options.get("MaxAIPlayers"), expected)
                    self.assertEqual(options.get("MaxPlayers"), "8")

    def test_races_keep_their_class(self):
        for n in range(4):
            self.assertEqual(classes(lsp.default_round_xml(1, n)), ("255", "255", "255"))


if __name__ == "__main__":
    unittest.main()
