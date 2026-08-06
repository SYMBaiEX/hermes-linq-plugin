"""Regression tests for model discovery of installed LINQ capabilities."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parent.parent


def _load_guidance():
    spec = importlib.util.spec_from_file_location("linq_guidance_test", ROOT / "guidance.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


guidance = _load_guidance()


class PlatformGuidanceTest(unittest.TestCase):
    def test_capability_denial_requires_runtime_inventory(self):
        hint = guidance.LINQ_PLATFORM_HINT

        self.assertIn("linq_list_capabilities", hint)
        self.assertIn("Never tell the user that these capabilities do not exist", hint)
        self.assertIn("linq_start_experience", hint)
        self.assertIn("linq_send_experience_card", hint)
        self.assertIn("dungeon GM", hint)
        self.assertIn("tool_search", hint)


if __name__ == "__main__":
    unittest.main()
