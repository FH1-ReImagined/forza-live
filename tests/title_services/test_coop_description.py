import unittest
from unittest import mock

from forza_live.title_services import lsp


class CoopDescriptionTest(unittest.TestCase):
    def test_chat_command_comes_before_the_map_path(self):
        with mock.patch.object(lsp, "client_features", lambda xuid: lsp.COOP_FEATURE), \
                mock.patch.object(lsp.campaign, "available", lambda: True):
            hoppers = lsp.hoppers_for(1)
        desc = next(h for h in hoppers if h["id"] == lsp.COOP_HOPPER)["description"]
        self.assertIn("/event", desc)
        self.assertIn("/events", desc)
        self.assertIn("Title Update 4", desc)
        self.assertLess(desc.index("/event"), desc.index("Details"))
        self.assertLess(desc.index("Title Update 4"), desc.index("Details"))


if __name__ == "__main__":
    unittest.main()
