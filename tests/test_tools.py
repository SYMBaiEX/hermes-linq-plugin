"""Focused tests for the conversation-native LINQ tool handlers."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest
from unittest import mock
import tempfile


ROOT = Path(__file__).resolve().parent.parent
PACKAGE = "_linq_tools_test"
SESSION = {
    "HERMES_SESSION_PLATFORM": "linq",
    "HERMES_SESSION_CHAT_ID": "chat-current",
    "HERMES_SESSION_MESSAGE_ID": "message-current",
    "HERMES_SESSION_USER_ID": "+15550000000",
}


def _load_module(name: str):
    qualified = f"{PACKAGE}.{name}"
    spec = importlib.util.spec_from_file_location(qualified, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[qualified] = module
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
auth = _load_module("auth")
linq_api = _load_module("linq_api")
games = _load_module("games")
experiences = _load_module("experiences")

gateway = types.ModuleType("gateway")
session_context = types.ModuleType("gateway.session_context")
session_context.get_session_env = lambda name, default="": SESSION.get(name, default)
sys.modules["gateway"] = gateway
sys.modules["gateway.session_context"] = session_context

tools = _load_module("tools")


class _FakeClient:
    instances = []

    def __init__(self, token, api_base):
        self.token = token
        self.api_base = api_base
        self.calls = []
        self.__class__.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def send_message(self, chat_id, **kwargs):
        self.calls.append(("send_message", chat_id, kwargs))
        return {"message_id": "question-1", "chat_id": chat_id}

    async def create_poll(self, chat_id, options, **kwargs):
        self.calls.append(("create_poll", chat_id, options, kwargs))
        return {"message_id": "poll-1", "options": [{"id": "option-1", "text": options[0]}]}

    async def send_reaction(self, message_id, reaction_type, **kwargs):
        self.calls.append(("send_reaction", message_id, reaction_type, kwargs))
        return True

    async def check_imessage_capability(self, address):
        self.calls.append(("check", address))
        return {"address": address, "available": True, "service": "iMessage"}

    async def get_location(self, chat_id):
        self.calls.append(("get_location", chat_id))
        return {
            "data": {
                "features": [
                    {
                        "geometry": {"coordinates": [-97.7, 30.2]},
                        "properties": {
                            "handle": "+15550000000",
                            "address": "123 Example Ave",
                        },
                    }
                ]
            }
        }

    async def send_imessage_app_card(self, chat_id, **kwargs):
        self.calls.append(("send_imessage_app_card", chat_id, kwargs))
        return {"message_id": "game-card-1"}

    async def update_imessage_app_card(self, message_id, **kwargs):
        self.calls.append(("update_imessage_app_card", message_id, kwargs))
        return {"message_id": "game-card-2"}


class ToolHandlerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _FakeClient.instances.clear()
        self.patches = (
            mock.patch.object(tools, "LinqClient", _FakeClient),
            mock.patch.object(tools, "_client_config", return_value=("token", "https://api.example/v3")),
        )
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_rich_message_infers_effect_and_utf16_decoration(self):
        result = json.loads(
            await tools._handle_rich_message(
                {"text": "🎮 go", "effect": "confetti", "text_animation": "jitter"}
            )
        )

        self.assertTrue(result["success"])
        call = _FakeClient.instances[-1].calls[0]
        self.assertEqual(call[0:2], ("send_message", "chat-current"))
        self.assertEqual(call[2]["effect"], {"type": "screen", "name": "confetti"})
        self.assertEqual(
            call[2]["text_decorations"],
            [{"range": [0, 5], "animation": "jitter"}],
        )

    async def test_capability_inventory_reports_runtime_party_configuration(self):
        with mock.patch.object(
            tools,
            "_configured_app",
            return_value={
                "name": "Hermes Arcade",
                "team_id": "ABCDEFGHIJ",
                "bundle_id": "com.example.messages",
            },
        ), mock.patch.object(
            tools,
            "experience_settings",
            return_value=("ignored.sqlite", "https://calls.example/join"),
        ):
            result = json.loads(await tools._handle_list_capabilities({}))

        self.assertTrue(result["success"])
        self.assertTrue(result["messagesExtension"]["partyCards"])
        self.assertIn("dungeon", result["hermesParty"]["kinds"])
        self.assertEqual(
            result["hermesParty"]["createThenSend"],
            ["linq_start_experience", "linq_send_experience_card"],
        )
        self.assertTrue(result["callHandoff"]["configured"])

    async def test_capability_inventory_rejects_an_invalid_call_handoff(self):
        with mock.patch.object(
            tools, "_configured_app", return_value=None
        ), mock.patch.object(
            tools,
            "experience_settings",
            return_value=("ignored.sqlite", "http://127.0.0.1/private"),
        ):
            result = json.loads(await tools._handle_list_capabilities({}))

        self.assertFalse(result["messagesExtension"]["configured"])
        self.assertFalse(result["callHandoff"]["configured"])

    async def test_create_poll_sends_question_then_native_poll(self):
        result = json.loads(
            await tools._handle_create_poll(
                {"question": "Choose a move", "options": ["Attack", "Defend"]}
            )
        )

        self.assertEqual(result["poll"]["message_id"], "poll-1")
        calls = _FakeClient.instances[-1].calls
        self.assertEqual([call[0] for call in calls], ["send_message", "create_poll"])
        self.assertEqual(calls[1][2], ["Attack", "Defend"])
        self.assertTrue(calls[1][3]["idempotency_key"].startswith("hermes-poll-"))

    async def test_reaction_defaults_to_triggering_message(self):
        await tools._handle_reaction(
            {"reaction_type": "custom", "custom_emoji": "🧠"}
        )

        call = _FakeClient.instances[-1].calls[0]
        self.assertEqual(call[1], "message-current")
        self.assertEqual(call[3]["custom_emoji"], "🧠")

    async def test_capability_never_returns_participant_address(self):
        result = json.loads(await tools._handle_check_imessage({}))

        self.assertEqual(
            result,
            {"success": True, "capability": {"available": True, "service": "iMessage"}},
        )

    def test_sanitizer_redacts_phone_values_and_voter_fields(self):
        result = tools._sanitize_response(
            {
                "summary": "vote from +15550000000",
                "voter_handle": {"handle": "+15550000000"},
            }
        )

        self.assertNotIn("+15550000000", json.dumps(result))
        self.assertEqual(result["voter_handle"], "<redacted>")

    async def test_location_keeps_address_but_redacts_handle(self):
        result = json.loads(await tools._handle_get_location({}))
        properties = result["location"]["data"]["features"][0]["properties"]

        self.assertEqual(properties["handle"], "<redacted>")
        self.assertEqual(properties["address"], "123 Example Ave")

    async def test_tools_reject_non_linq_sessions(self):
        with mock.patch.dict(SESSION, {"HERMES_SESSION_PLATFORM": "telegram"}):
            with self.assertRaises(RuntimeError):
                await tools._handle_rich_message({"text": "nope"})

    async def test_tic_tac_toe_start_and_play_send_strict_cards(self):
        app = {"name": "Linq Games", "team_id": "ABCDEFGHIJ", "bundle_id": "com.example.games"}
        with mock.patch.object(tools, "_configured_app", return_value=app):
            started = json.loads(await tools._handle_start_tic_tac_toe({}))
            played = json.loads(await tools._handle_play_tic_tac_toe({"state_url": "https://linq.symbaiex.com/linq/apps/tic-tac-toe?v=1&board=x--------&turn=o"}))

        first, second = [instance.calls[0] for instance in _FakeClient.instances[-2:]]
        self.assertEqual(first[0:2], ("send_imessage_app_card", "chat-current"))
        self.assertEqual(first[2]["url"], "https://linq.symbaiex.com/linq/apps/tic-tac-toe?v=1&board=---------&turn=x")
        self.assertEqual(second[2]["url"], "https://linq.symbaiex.com/linq/apps/tic-tac-toe?v=1&board=x---o----&turn=x")
        self.assertTrue(first[2]["interactive"])
        self.assertEqual(started["message_id"], "game-card-1")
        self.assertEqual(played["state_url"], second[2]["url"])

    async def test_tic_tac_toe_rejects_wrong_turn_and_invalid_state(self):
        with self.assertRaises(games.GameError):
            await tools._handle_play_tic_tac_toe({"state_url": "https://linq.symbaiex.com/linq/apps/tic-tac-toe?v=1&board=---------&turn=x"})

    async def test_experience_tools_scope_cards_to_current_chat_and_send_safe_url(self):
        with tempfile.TemporaryDirectory() as directory:
            store = tools.ExperienceStore(f"{directory}/party.sqlite", secret=b"x" * 32)
            with mock.patch.object(tools, "_experience_store", return_value=store), mock.patch.object(tools, "_configured_app", return_value={"name": "Cards", "team_id": "ABCDEFGHIJ", "bundle_id": "com.example.cards"}):
                started = json.loads(await tools._handle_start_experience({"kind": "pet", "data": {"name": "Mochi"}}))
                card = started["experience"]
                advanced = json.loads(await tools._handle_advance_experience({"experience_id": card["id"], "revision": 0, "action": {"type": "care"}}))
                sent = json.loads(await tools._handle_send_experience_card({"experience_id": card["id"]}))
                updated = json.loads(await tools._handle_update_experience_card({"experience_id": card["id"]}))
                with mock.patch.dict(SESSION, {"HERMES_SESSION_CHAT_ID": "other-chat"}):
                    with self.assertRaises(experiences.OwnershipDenied):
                        await tools._handle_read_experience({"experience_id": card["id"]})
        self.assertEqual(advanced["experience"]["revision"], 1)
        self.assertNotIn("chat-current", json.dumps(sent))
        self.assertIn("/linq/apps/experience/", _FakeClient.instances[-2].calls[0][2]["url"])
        self.assertEqual(_FakeClient.instances[-1].calls[0][0:2], ("update_imessage_app_card", "message-current"))
        self.assertEqual(updated["card"]["message_id"], "game-card-2")

    async def test_experience_advance_rejects_malformed_identifiers_and_revisions(self):
        valid = {"experience_id": "card_123", "revision": 0, "action": {"type": "care"}}
        for changes in (
            {"experience_id": 123},
            {"experience_id": "../card"},
            {"revision": None},
            {"revision": True},
            {"revision": -1},
            {"command_id": 123},
            {"command_id": "x" * 129},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    await tools._handle_advance_experience({**valid, **changes})

    def test_experience_store_configuration_is_cached(self):
        with tempfile.TemporaryDirectory() as directory:
            path = f"{directory}/party.sqlite"
            sentinel = object()
            tools._experience_store_for.cache_clear()
            self.addCleanup(tools._experience_store_for.cache_clear)
            with mock.patch.dict(
                tools.os.environ,
                {"LINQ_EXPERIENCE_DB": path, "LINQ_CALL_HANDOFF_URL": "https://calls.example/join"},
            ), mock.patch.object(tools, "_extra_config", return_value={}), mock.patch.object(
                tools, "experience_secret", return_value=b"x" * 32
            ) as secret, mock.patch.object(
                tools, "ExperienceStore", return_value=sentinel
            ) as constructor:
                self.assertIs(tools._experience_store(), sentinel)
                self.assertIs(tools._experience_store(), sentinel)
            secret.assert_called_once_with(path)
            constructor.assert_called_once_with(
                path, secret=b"x" * 32, call_url="https://calls.example/join"
            )


class RegistrationTest(unittest.TestCase):
    def test_registers_async_tools_and_gates_app_cards(self):
        calls = []
        ctx = types.SimpleNamespace(register_tool=lambda **kwargs: calls.append(kwargs))

        tools.register_tools(ctx)

        names = {call["name"] for call in calls}
        self.assertIn("linq_list_capabilities", names)
        self.assertIn("linq_create_poll", names)
        self.assertIn("linq_update_app_card", names)
        self.assertIn("linq_start_tic_tac_toe", names)
        self.assertIn("linq_play_tic_tac_toe", names)
        self.assertIn("linq_start_experience", names)
        self.assertIn("linq_send_experience_card", names)
        self.assertTrue(all(call["is_async"] for call in calls))
        app_call = next(call for call in calls if call["name"] == "linq_send_app_card")
        self.assertIs(app_call["check_fn"], tools._app_card_available)
        update_call = next(call for call in calls if call["name"] == "linq_update_app_card")
        self.assertIs(update_call["check_fn"], tools._tool_available)
        game_call = next(call for call in calls if call["name"] == "linq_start_tic_tac_toe")
        self.assertIs(game_call["check_fn"], tools._app_card_available)
        for name in (
            "linq_start_experience",
            "linq_read_experience",
            "linq_advance_experience",
        ):
            experience_call = next(call for call in calls if call["name"] == name)
            self.assertIs(experience_call["check_fn"], tools._tool_available)


if __name__ == "__main__":
    unittest.main()
