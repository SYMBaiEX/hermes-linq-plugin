"""Security and reducer coverage for durable Hermes Party cards."""
from __future__ import annotations

import importlib.util
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("linq_experiences_test", ROOT / "experiences.py")
experiences = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = experiences
assert SPEC.loader
SPEC.loader.exec_module(experiences)


class ExperienceStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "cards.sqlite3")
        self.secret = b"test-owner-secret" * 2
        self.store = experiences.ExperienceStore(self.path, secret=self.secret)

    def tearDown(self):
        self.tmp.cleanup()

    def test_restart_persists_state_without_chat_identifier(self):
        card = self.store.create("chat-alpha", "pet", {"name": "Mochi"})
        moved = self.store.advance(card["id"], "chat-alpha", {"type": "care"}, revision=0, command_id="m1")
        restarted = experiences.ExperienceStore(self.path, secret=self.secret)
        read = restarted.read(card["id"], "chat-alpha")
        self.assertEqual(read, moved)
        self.assertNotIn("chat-alpha", Path(self.path).read_bytes().decode("latin1"))
        if os.name != "nt":
            self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_generated_ownership_key_is_stable_and_private(self):
        generated_path = str(Path(self.tmp.name) / "generated.sqlite3")
        with mock.patch.object(
            experiences.secrets, "token_bytes", return_value=b"\n" * 32
        ):
            first = experiences.experience_secret(generated_path)
        second = experiences.experience_secret(generated_path)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 32)
        if os.name != "nt":
            self.assertEqual(os.stat(f"{generated_path}.key").st_mode & 0o777, 0o600)

    def test_missing_ownership_key_fails_closed_for_existing_database(self):
        orphaned_path = Path(self.tmp.name) / "orphaned.sqlite3"
        orphaned_path.write_bytes(b"existing state")
        with self.assertRaisesRegex(experiences.ExperienceError, "ownership key is missing"):
            experiences.experience_secret(str(orphaned_path))

    def test_cross_chat_denied_and_commands_are_idempotent(self):
        card = self.store.create("chat-alpha", "pet")
        with self.assertRaises(experiences.OwnershipDenied):
            self.store.read(card["id"], "chat-beta")
        first = self.store.advance(card["id"], "chat-alpha", {"type": "care"}, revision=0, command_id="same")
        second = self.store.advance(card["id"], "chat-alpha", {"type": "care"}, revision=0, command_id="same")
        self.assertEqual(first, second)
        with self.assertRaises(experiences.ExperienceError):
            self.store.advance(card["id"], "chat-alpha", {"type": "care", "mood": "different"}, revision=0, command_id="same")
        with self.assertRaises(experiences.RevisionConflict):
            self.store.advance(card["id"], "chat-alpha", {"type": "care"}, revision=0, command_id="new")

    def test_rejects_sensitive_and_oversized_public_data(self):
        invalid = (
            ("location_quest", {"coordinates": [1, 2]}),
            ("mission", {"items": [{"owner": "person@example.com"}]}),
            ("mission", {"items": [{"owner_name": "Person", "gps": {"x": 1, "y": 2}}]}),
            ("commerce", {"cart": [{"title": "Item", "cvv": "123"}]}),
            ("commerce", {"cart": [{"title": "Item", "description": {"cvv": "123"}}]}),
            ("commerce", {"cart": [{"title": "Item", "unit_price": math.nan}]}),
            ("trivia", {"options": [{"email": "person@example.com"}]}),
            ("pet", {"name": "x" * 513}),
        )
        for kind, data in invalid:
            with self.subTest(kind=kind, data=data):
                with self.assertRaises(experiences.ExperienceError):
                    self.store.create("chat", kind, data)

    def test_public_contract_matches_the_messages_extension(self):
        card = self.store.create("chat", "trivia", {"question": "Ready?", "options": ["Yes", "No"], "answer": 0})
        self.assertEqual(set(card), {"version", "id", "kind", "revision", "title", "summary", "status", "payload", "actions"})
        self.assertEqual(card["version"], 1)
        self.assertEqual(card["kind"], "trivia")
        self.assertIsInstance(card["revision"], int)
        self.assertNotIn("answer", card["payload"])
        self.assertEqual(card["actions"][0]["operation"], "answer")
        self.assertEqual(card["actions"][0]["metadata"], {"choice": 0})


class ReducerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "reducers.sqlite3")
        self.secret = b"test-reducer-secret" * 2
        self.store = experiences.ExperienceStore(self.path, secret=self.secret)

    def tearDown(self):
        self.tmp.cleanup()

    def test_each_kind_has_a_functional_reducer(self):
        actions = {
            "connect_four": {"type": "drop", "column": 3}, "trivia": {"type": "answer", "choice": 0},
            "dungeon": {"type": "choose", "choice": "open the door"}, "mission": {"type": "approve", "approved": True},
            "creation": {"type": "add", "item": "a star"}, "pet": {"type": "care", "mood": "excited"},
            "profile": {"type": "progress", "amount": 1},
            "location_quest": {"type": "progress", "amount": 2}, "dashboard": {"type": "toggle", "id": "t1"},
            "collectible": {"type": "select", "id": "s1"}, "commerce": {"type": "approve", "approved": True},
            "call": {"type": "handoff"},
        }
        expectations = {
            "connect_four": lambda result: result["board"].count("H") == 1,
            "trivia": lambda result: result["answered"] is True,
            "dungeon": lambda result: result["log"] == ["open the door"],
            "mission": lambda result: result["status"] == "approved",
            "creation": lambda result: result["items"] == ["a star"],
            "pet": lambda result: result["xp"] == 1 and result["mood"] == "excited",
            "profile": lambda result: result["xp"] == 1,
            "location_quest": lambda result: result["phase"] == "in_progress" and result["progress"] == 2,
            "dashboard": lambda result: result["tasks"][0]["done"] is True,
            "collectible": lambda result: result["selected"] == "s1",
            "commerce": lambda result: result["approval"] == "approved",
            "call": lambda result: result["handoff"] == "requested",
        }
        for kind, action in actions.items():
            with self.subTest(kind=kind):
                if kind == "dashboard":
                    data = {"tasks": [{"id": "t1", "done": False}]}
                elif kind == "collectible":
                    data = {"stickers": [{"id": "s1", "title": "Star"}]}
                else:
                    data = {}
                call_url = "https://calls.example/handoff" if kind == "call" else ""
                state = experiences.initial_state(kind, data, call_url=call_url)
                result = experiences.reduce(kind, state, action)
                self.assertTrue(expectations[kind](result), result)

    def test_call_and_commerce_are_safely_gated(self):
        call = experiences.initial_state("call")
        self.assertEqual(call["availability"], "unavailable")
        with self.assertRaises(experiences.ExperienceError): experiences.reduce("call", call, {"type": "handoff"})
        commerce = experiences.reduce("commerce", experiences.initial_state("commerce"), {"type": "approve", "approved": True})
        self.assertEqual(commerce["approval"], "approved")
        self.assertNotIn("charge", json.dumps(commerce).lower())
        with self.assertRaises(experiences.ExperienceError): experiences.reduce("commerce", commerce, {"type": "approve", "approved": False})
        with self.assertRaises(experiences.ExperienceError): experiences.reduce("mission", experiences.initial_state("mission"), {"type": "approve", "approved": "false"})

    def test_call_url_is_private_until_one_time_handoff(self):
        store = experiences.ExperienceStore(self.path, secret=self.secret, call_url="https://calls.example/join")
        card = store.create("chat", "call")
        self.assertNotIn("call_url", card["payload"])
        opened = store.advance(card["id"], "chat", {"type": "handoff"}, revision=0, command_id="handoff")
        self.assertEqual(opened["payload"]["call_url"], "https://calls.example/join")
        with self.assertRaises(experiences.ExperienceError):
            store.advance(card["id"], "chat", {"type": "handoff"}, revision=1, command_id="again")

    def test_collectible_requires_the_trusted_party_host(self):
        for url in (
            "https://localhost/image.png",
            "https://127.0.0.1/image.png",
            "https://user:pass@example.com/image.png",
            "https://cdn.example.com/image.png",
            "https://evil-linq.symbaiex.com/image.png",
        ):
            with self.subTest(url=url):
                with self.assertRaises(experiences.ExperienceError):
                    self.store.create("chat", "collectible", {"collectible_image_url": url})
        card = self.store.create(
            "chat", "collectible",
            {"collectible_image_url": "https://linq.symbaiex.com/collectibles/star.png"},
        )
        self.assertEqual(
            card["payload"]["collectible_image_url"],
            "https://linq.symbaiex.com/collectibles/star.png",
        )

    def test_connect_four_reply_blocks_an_immediate_loss(self):
        state = experiences.initial_state("connect_four")
        state["board"][35:38] = ["H", "H", "H"]
        result = experiences.reduce("connect_four", state, {"type": "drop", "column": 6})
        self.assertEqual(result["board"][38], "A")

    def test_connect_four_stops_after_a_human_win(self):
        state = experiences.initial_state("connect_four")
        state["board"][35:38] = ["H", "H", "H"]
        result = experiences.reduce("connect_four", state, {"type": "drop", "column": 3})
        self.assertEqual(result["status"], "human_won")
        self.assertEqual(result["board"].count("A"), 0)


if __name__ == "__main__":
    unittest.main()
