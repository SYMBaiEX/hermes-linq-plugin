"""Regression tests for Hermes' generated-image delivery hooks.

The plugin normally imports the host Hermes gateway package.  These tests
provide the smallest compatible host surface so the adapter's outbound media
contract remains testable in the standalone plugin repository.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
from pathlib import Path
import sys
import types
import unittest
from unittest import mock
import tempfile
from urllib.parse import unquote


ROOT = Path(__file__).resolve().parent.parent
PACKAGE = "_linq_adapter_media_test"


class _Platform:
    def __init__(self, value):
        self.value = value


class _PlatformConfig:
    extra = {}


class _SendResult:
    def __init__(
        self, success, message_id=None, error=None, retryable=False, raw_response=None
    ):
        self.success = success
        self.message_id = message_id
        self.error = error
        self.retryable = retryable
        self.raw_response = raw_response


class _BasePlatformAdapter:
    def build_source(self, **kwargs):
        return kwargs

    async def send_multiple_images(
        self, chat_id, images, metadata=None, human_delay=0.0
    ):
        for image_url, alt_text in images:
            if human_delay:
                await asyncio.sleep(human_delay)
            if image_url.startswith("file://"):
                await self.send_image_file(
                    chat_id=chat_id,
                    image_path=unquote(image_url[7:]),
                    caption=alt_text or None,
                    metadata=metadata,
                )
            else:
                await self.send_image(
                    chat_id=chat_id,
                    image_url=image_url,
                    caption=alt_text or None,
                    metadata=metadata,
        )


class _MessageEvent:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def _load_adapter_module():
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(ROOT)]
    sys.modules[PACKAGE] = package

    gateway = types.ModuleType("gateway")
    gateway_config = types.ModuleType("gateway.config")
    gateway_platforms = types.ModuleType("gateway.platforms")
    gateway_base = types.ModuleType("gateway.platforms.base")
    gateway_config.Platform = _Platform
    gateway_config.PlatformConfig = _PlatformConfig
    gateway_base.BasePlatformAdapter = _BasePlatformAdapter
    gateway_base.MessageEvent = _MessageEvent
    gateway_base.MessageType = type("MessageType", (), {"TEXT": "text", "PHOTO": "photo"})
    gateway_base.SendResult = _SendResult
    sys.modules.update(
        {
            "gateway": gateway,
            "gateway.config": gateway_config,
            "gateway.platforms": gateway_platforms,
            "gateway.platforms.base": gateway_base,
        }
    )

    name = f"{PACKAGE}.adapter"
    spec = importlib.util.spec_from_file_location(name, ROOT / "adapter.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


adapter = _load_adapter_module()


class _GameRequest:
    def __init__(self, rel_url):
        self.rel_url = types.SimpleNamespace(query_string=rel_url.removeprefix("?"))


class _GameResponse:
    def __init__(self, *, status=200, text="", headers=None, **_kwargs):
        self.status = status
        self.body = text.encode("utf-8")
        self.headers = headers or {}


class _ExperienceRequest:
    def __init__(self, identifier, body=b"", content_length=None):
        self.match_info = {"experience_id": identifier}
        self._body = body
        self.content_length = len(body) if content_length is None else content_length

    async def read(self):
        return self._body


class TicTacToePageTest(unittest.IsolatedAsyncioTestCase):
    async def test_page_renders_non_sensitive_state_with_security_headers(self):
        with mock.patch.object(adapter, "web", types.SimpleNamespace(Response=_GameResponse)):
            response = await adapter._handle_tic_tac_toe_page(
                _GameRequest("?v=1&board=x--------&turn=o")
            )

        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("default-src 'none'", response.headers["Content-Security-Policy"])
        self.assertIn(b"O&#x27;s turn", response.body)
        self.assertNotIn(b"token", response.body.lower())

    async def test_page_rejects_invalid_state(self):
        with mock.patch.object(adapter, "web", types.SimpleNamespace(Response=_GameResponse)):
            response = await adapter._handle_tic_tac_toe_page(
                _GameRequest("?v=1&board=---------&turn=x&extra=1")
            )
        self.assertEqual(response.status, 400)
        self.assertEqual(response.headers["Cache-Control"], "no-store")


class ExperienceRouteTest(unittest.IsolatedAsyncioTestCase):
    async def test_public_routes_are_bounded_and_have_security_headers(self):
        with tempfile.TemporaryDirectory() as directory:
            store = adapter.ExperienceStore(f"{directory}/state.sqlite", secret=b"x" * 32)
            card = store.create("private-chat", "pet", {"name": "Mochi"})
            page, state, action = adapter._experience_routes(store)
            with mock.patch.object(adapter, "web", types.SimpleNamespace(Response=_GameResponse)):
                got = await state(_ExperienceRequest(card["id"]))
                rendered = await page(_ExperienceRequest(card["id"]))
                missing = await page(_ExperienceRequest("does-not-exist"))
                posted = await action(_ExperienceRequest(card["id"], b'{"revision":0,"command_id":"a","action":{"type":"care"}}'))
                conflict = await action(_ExperienceRequest(card["id"], b'{"revision":0,"command_id":"b","action":{"type":"care"}}'))
                large = await action(_ExperienceRequest(card["id"], b"x" * 9000))
                spoofed = await action(
                    _ExperienceRequest(card["id"], b"x" * 9000, content_length=10)
                )
        self.assertEqual(got.status, 200)
        self.assertNotIn(b"private-chat", got.body)
        self.assertEqual(rendered.status, 200)
        self.assertNotIn(b"private-chat", rendered.body)
        self.assertEqual(rendered.headers["X-Frame-Options"], "DENY")
        self.assertEqual(missing.status, 404)
        self.assertEqual(posted.status, 200)
        self.assertEqual(conflict.status, 409)
        self.assertEqual(large.status, 413)
        self.assertEqual(spoofed.status, 413)
        self.assertEqual(got.headers["Cache-Control"], "no-store")
        self.assertIn("default-src 'none'", got.headers["Content-Security-Policy"])

    async def test_public_routes_map_database_failures_to_retryable_status(self):
        store = mock.Mock()
        store.read.side_effect = adapter.sqlite3.OperationalError("locked")
        store.advance.side_effect = adapter.sqlite3.OperationalError("locked")
        page, state, action = adapter._experience_routes(store)
        with mock.patch.object(
            adapter, "web", types.SimpleNamespace(Response=_GameResponse)
        ), mock.patch.object(adapter.logger, "exception"):
            rendered = await page(_ExperienceRequest("card_1"))
            loaded = await state(_ExperienceRequest("card_1"))
            advanced = await action(
                _ExperienceRequest(
                    "card_1",
                    b'{"revision":0,"command_id":"a","action":{"type":"care"}}',
                )
            )
        self.assertEqual(rendered.status, 503)
        self.assertEqual(loaded.status, 503)
        self.assertEqual(advanced.status, 503)

    async def test_get_chat_info_uses_cached_group_type(self):
        instance = object.__new__(adapter.LinqAdapter)
        instance._chat_types = {"group-chat": "group"}
        self.assertEqual((await instance.get_chat_info("group-chat"))["type"], "group")


class _FakeLinqClient:
    def __init__(self):
        self.uploads = []
        self.messages = []
        self.edits = []
        self.edit_failures = []
        self.voice_memos = []
        self.upload_options = []

    async def upload_attachment(self, path, **kwargs):
        self.uploads.append(path)
        self.upload_options.append(kwargs)
        return "att-generated"

    async def send_message(self, chat_id, **kwargs):
        self.messages.append((chat_id, kwargs))
        return {"message_id": "msg-generated"}

    async def edit_message(self, message_id, text):
        self.edits.append((message_id, text))
        if self.edit_failures:
            raise self.edit_failures.pop(0)
        return {"id": message_id}

    async def send_voice_memo(self, chat_id, **kwargs):
        self.voice_memos.append((chat_id, kwargs))
        return {"voice_memo": {"id": "voice-1"}}


class GeneratedImageDeliveryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = _FakeLinqClient()
        self.instance = object.__new__(adapter.LinqAdapter)
        self.instance._client = self.client

    async def test_send_image_file_uploads_and_sends_attachment(self):
        path = r"C:\Users\austi\generated image.png"
        result = await self.instance.send_image_file(
            chat_id="chat-1", image_path=path, caption="Here it is"
        )

        self.assertTrue(result.success)
        self.assertEqual(result.message_id, "msg-generated")
        self.assertEqual(self.client.uploads, [path])
        self.assertEqual(
            self.client.messages,
            [
                (
                    "chat-1",
                    {
                        "text": "Here it is",
                        "attachment_id": "att-generated",
                        "reply_to_message_id": None,
                    },
                )
            ],
        )

    async def test_duplicate_generated_file_is_uploaded_once(self):
        uri = "file://C%3A%5CUsers%5Causti%5Cgenerated%20image.png"
        await self.instance.send_multiple_images(
            chat_id="chat-1",
            images=[(uri, ""), (uri, "")],
        )

        self.assertEqual(
            self.client.uploads,
            [r"C:\Users\austi\generated image.png"],
        )
        self.assertEqual(len(self.client.messages), 1)

    async def test_edit_message_uses_native_edit_and_enforces_limit(self):
        for index in range(5):
            result = await self.instance.edit_message(
                "chat-1", "msg-progress", f"step {index}"
            )
            self.assertTrue(result.success)

        exhausted = await self.instance.edit_message(
            "chat-1", "msg-progress", "one edit too many"
        )

        self.assertFalse(exhausted.success)
        self.assertEqual(len(self.client.edits), 5)

    async def test_edit_message_retries_transient_queued_message_race(self):
        self.client.edit_failures.append(
            adapter.LinqApiError(
                500,
                '{"error":{"code":3006,"message":"Cannot edit message"}}',
            )
        )

        with mock.patch.object(adapter.asyncio, "sleep") as sleep:
            result = await self.instance.edit_message(
                "chat-1", "msg-progress", "now ready"
            )

        self.assertTrue(result.success)
        self.assertEqual(len(self.client.edits), 2)
        sleep.assert_awaited_once_with(0.5)

    async def test_send_voice_uploads_native_voice_memo(self):
        with mock.patch.object(adapter.os.path, "getsize", return_value=1024):
            result = await self.instance.send_voice(
                "chat-1", r"C:\Users\austi\speech.m4a"
            )

        self.assertTrue(result.success)
        self.assertEqual(result.message_id, "voice-1")
        self.assertEqual(self.client.uploads, [r"C:\Users\austi\speech.m4a"])
        self.assertEqual(
            self.client.voice_memos,
            [("chat-1", {"attachment_id": "att-generated"})],
        )

    async def test_send_voice_rejects_oversized_file_before_upload(self):
        with mock.patch.object(
            adapter.os.path,
            "getsize",
            return_value=adapter._MAX_VOICE_MEMO_BYTES + 1,
        ):
            result = await self.instance.send_voice(
                "chat-1", r"C:\Users\austi\too-large.m4a"
            )

        self.assertFalse(result.success)
        self.assertFalse(result.retryable)
        self.assertIn("10 MB", result.error)
        self.assertEqual(self.client.uploads, [])

    def test_standalone_media_item_normalizes_tuple_and_file_uri(self):
        path, is_voice = adapter._standalone_media_item(
            ("file:///tmp/voice%20memo.m4a", True)
        )

        self.assertEqual(path, os.path.normpath("/tmp/voice memo.m4a"))
        self.assertTrue(is_voice)

    def test_standalone_voice_size_check_rejects_before_upload(self):
        with mock.patch.object(
            adapter.os.path,
            "getsize",
            return_value=adapter._MAX_VOICE_MEMO_BYTES + 1,
        ):
            with self.assertRaisesRegex(ValueError, "10 MB"):
                adapter._ensure_voice_memo_size("/tmp/too-large.m4a")

    async def test_send_document_uploads_with_user_facing_filename(self):
        result = await self.instance.send_document(
            "chat-1",
            r"C:\Users\austi\report.pdf",
            caption="Your report",
            file_name="report.pdf",
        )

        self.assertTrue(result.success)
        self.assertEqual(self.client.upload_options[-1], {"filename": "report.pdf"})
        self.assertEqual(
            self.client.messages[-1][1],
            {
                "text": "Your report",
                "attachment_id": "att-generated",
                "reply_to_message_id": None,
            },
        )

    async def test_send_video_uploads_local_file(self):
        result = await self.instance.send_video(
            "chat-1", r"C:\Users\austi\clip.mp4", caption="A clip"
        )

        self.assertTrue(result.success)
        self.assertEqual(self.client.uploads[-1], r"C:\Users\austi\clip.mp4")

    async def test_reaction_event_becomes_agent_input(self):
        captured = []

        async def capture(event):
            captured.append(event)

        self.instance.handle_message = capture
        await self.instance._dispatch_reaction(
            {
                "event_id": "event-1",
                "created_at": "2026-08-05T12:00:00Z",
                "data": {
                    "chat_id": "chat-1",
                    "message_id": "msg-1",
                    "from": "+15550000000",
                    "is_from_me": False,
                    "reaction_type": "custom",
                    "custom_emoji": "🎮",
                },
            },
            "reaction.added",
        )

        self.assertEqual(len(captured), 1)
        self.assertIn("🎮", captured[0].text)
        self.assertEqual(captured[0].reply_to_message_id, "msg-1")


if __name__ == "__main__":
    unittest.main()
