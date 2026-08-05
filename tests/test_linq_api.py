"""Unit tests for the Linq API client's outbound media paths.

Unlike test_signing.py these exercise ``linq_api.LinqClient``, which requires
httpx to construct; they self-skip when httpx is not installed so the suite
still runs anywhere.  No network — a fake transport is injected via the
client's ``client=`` parameter.
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import linq_api  # noqa: E402


class LocalMediaPathTest(unittest.TestCase):
    def test_decodes_posix_file_uri_and_localhost(self):
        with mock.patch.object(linq_api.os, "name", "posix"):
            self.assertEqual(
                linq_api.local_media_path("file:///tmp/generated%20image.png"),
                "/tmp/generated image.png",
            )
            self.assertEqual(
                linq_api.local_media_path("file://localhost/tmp/generated.png"),
                "/tmp/generated.png",
            )

    def test_decodes_windows_drive_and_unc_file_uris(self):
        with mock.patch.object(linq_api.os, "name", "nt"):
            self.assertEqual(
                linq_api.local_media_path(
                    "file:///C:/Users/austi/AppData/Local/generated%20image.png"
                ),
                r"C:\Users\austi\AppData\Local\generated image.png",
            )
            self.assertEqual(
                linq_api.local_media_path("file://media-server/share/generated.png"),
                r"\\media-server\share\generated.png",
            )
            self.assertEqual(
                linq_api.local_media_path(
                    "file://C%3A%5CUsers%5Causti%5Cgenerated%20image.png"
                ),
                r"C:\Users\austi\generated image.png",
            )

    def test_leaves_plain_paths_and_https_urls_unchanged(self):
        for source in (r"C:\generated\image.png", "https://cdn.example.com/image.png"):
            with self.subTest(source=source):
                self.assertEqual(linq_api.local_media_path(source), source)

    def test_api_error_string_redacts_phone_numbers(self):
        error = linq_api.LinqApiError(400, "recipient +15551234567 is invalid")

        self.assertNotIn("+15551234567", str(error))
        self.assertIn("<redacted-phone>", str(error))


class _FakeResponse:
    def __init__(self, status_code=200, json_data=None, text=""):
        self.status_code = status_code
        self._json = json_data
        self.text = text
        self.headers = {}

    @property
    def is_success(self):
        return 200 <= self.status_code < 300

    def json(self):
        if self._json is None:
            raise ValueError("no json body")
        return self._json


class _FakeAsyncClient:
    """Mimics the httpx.AsyncClient surface LinqClient touches."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    async def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return self._responses.pop(0)

    async def aclose(self):
        pass


@unittest.skipUnless(linq_api.HTTPX_AVAILABLE, "httpx not installed")
class UploadAttachmentTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".png")
        self.blob = b"\x89PNG fake image bytes"
        with os.fdopen(fd, "wb") as fh:
            fh.write(self.blob)
        self.addCleanup(os.unlink, self.path)

    async def test_upload_flow_presigns_then_puts_bytes(self):
        fake = _FakeAsyncClient(
            [
                _FakeResponse(
                    200,
                    json_data={
                        "attachment_id": "att-1",
                        "upload_url": "https://uploads.example.com/presigned",
                        "http_method": "PUT",
                        "required_headers": {
                            "Content-Type": "image/png",
                            "Content-Length": str(len(self.blob)),
                        },
                    },
                ),
                _FakeResponse(200),
            ]
        )
        client = linq_api.LinqClient("tok", client=fake)
        attachment_id = await client.upload_attachment(self.path)

        self.assertEqual(attachment_id, "att-1")
        create, put = fake.calls
        self.assertEqual(create["method"], "POST")
        self.assertTrue(create["url"].endswith("/attachments"))
        self.assertEqual(create["json"]["size_bytes"], len(self.blob))
        self.assertEqual(create["json"]["content_type"], "image/png")
        self.assertEqual(put["method"], "PUT")
        self.assertEqual(put["url"], "https://uploads.example.com/presigned")
        self.assertEqual(put["content"], self.blob)
        # required_headers forwarded verbatim, and no bearer auth on the
        # presigned PUT.
        self.assertEqual(put["headers"]["Content-Type"], "image/png")
        self.assertNotIn("Authorization", put["headers"])

    async def test_upload_raises_on_failed_presign(self):
        fake = _FakeAsyncClient([_FakeResponse(422, text="unsupported type")])
        client = linq_api.LinqClient("tok", client=fake)
        with self.assertRaises(linq_api.LinqApiError):
            await client.upload_attachment(self.path)

    async def test_oversized_file_fails_before_opening(self):
        client = linq_api.LinqClient("tok", client=_FakeAsyncClient([]))
        with (
            mock.patch.object(linq_api, "_MAX_ATTACHMENT_BYTES", len(self.blob) - 1),
            mock.patch("builtins.open", side_effect=AssertionError("file was opened")),
        ):
            with self.assertRaises(linq_api.LinqApiError) as raised:
                await client.upload_attachment(self.path)
        self.assertEqual(raised.exception.status, 413)

    async def test_upload_raises_on_failed_put(self):
        fake = _FakeAsyncClient(
            [
                _FakeResponse(
                    200,
                    json_data={
                        "attachment_id": "att-1",
                        "upload_url": "https://uploads.example.com/presigned",
                    },
                ),
                _FakeResponse(403, text="signature mismatch"),
            ]
        )
        client = linq_api.LinqClient("tok", client=fake)
        with self.assertRaises(linq_api.LinqApiError):
            await client.upload_attachment(self.path)


@unittest.skipUnless(linq_api.HTTPX_AVAILABLE, "httpx not installed")
class SendMessageMediaTest(unittest.IsolatedAsyncioTestCase):
    async def test_attachment_id_builds_media_part(self):
        fake = _FakeAsyncClient(
            [_FakeResponse(200, json_data={"chat_id": "c1", "message": {"id": "m1"}})]
        )
        client = linq_api.LinqClient("tok", client=fake)
        result = await client.send_message("c1", text="here", attachment_id="att-1")

        self.assertEqual(result["message_id"], "m1")
        parts = fake.calls[0]["json"]["message"]["parts"]
        self.assertIn({"type": "text", "value": "here"}, parts)
        self.assertIn({"type": "media", "attachment_id": "att-1"}, parts)

    async def test_requires_some_content(self):
        client = linq_api.LinqClient("tok", client=_FakeAsyncClient([]))
        with self.assertRaises(ValueError):
            await client.send_message("c1")

    async def test_link_url_builds_native_rich_link_part(self):
        fake = _FakeAsyncClient(
            [_FakeResponse(200, json_data={"chat_id": "c1", "message": {"id": "m1"}})]
        )
        client = linq_api.LinqClient("tok", client=fake)

        await client.send_message("c1", link_url="https://example.com/game")

        self.assertEqual(
            fake.calls[0]["json"]["message"]["parts"],
            [{"type": "link", "value": "https://example.com/game"}],
        )

    async def test_rich_link_cannot_be_combined_with_text(self):
        client = linq_api.LinqClient("tok", client=_FakeAsyncClient([]))

        with self.assertRaisesRegex(ValueError, "only part"):
            await client.send_message(
                "c1", text="Open this", link_url="https://example.com/game"
            )

    async def test_public_media_and_rich_links_require_https(self):
        client = linq_api.LinqClient("tok", client=_FakeAsyncClient([]))

        with self.assertRaisesRegex(ValueError, "HTTPS"):
            await client.send_message("c1", media_url="http://example.com/image.png")
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            await client.send_message("c1", link_url="file:///tmp/game.html")

        with self.assertRaisesRegex(ValueError, "2048"):
            await client.send_message(
                "c1", media_url="https://example.com/" + ("a" * 2049)
            )

    async def test_rich_link_enforces_documented_length_limit(self):
        client = linq_api.LinqClient("tok", client=_FakeAsyncClient([]))

        with self.assertRaisesRegex(ValueError, "2048"):
            await client.send_message(
                "c1", link_url="https://example.com/" + ("a" * 2049)
            )

    async def test_rich_message_options_follow_v3_shape(self):
        fake = _FakeAsyncClient(
            [_FakeResponse(200, json_data={"chat_id": "c1", "message": {"id": "m1"}})]
        )
        client = linq_api.LinqClient("tok", client=fake)

        await client.send_message(
            "c1",
            text="Hello world",
            effect={"type": "screen", "name": "confetti"},
            text_decorations=[{"range": [0, 5], "style": "bold"}],
            preferred_service="iMessage",
            idempotency_key="send-1",
            reply_to_message_id="parent",
            reply_to_part_index=1,
        )

        message = fake.calls[0]["json"]["message"]
        self.assertEqual(message["effect"], {"type": "screen", "name": "confetti"})
        self.assertEqual(message["preferred_service"], "iMessage")
        self.assertEqual(message["idempotency_key"], "send-1")
        self.assertEqual(message["reply_to"], {"message_id": "parent", "part_index": 1})
        self.assertEqual(message["parts"][0]["text_decorations"][0]["style"], "bold")


@unittest.skipUnless(linq_api.HTTPX_AVAILABLE, "httpx not installed")
class RichCapabilityTest(unittest.IsolatedAsyncioTestCase):
    async def test_edit_message_uses_patch_and_part_index(self):
        fake = _FakeAsyncClient([_FakeResponse(200, json_data={"id": "m1"})])
        client = linq_api.LinqClient("tok", client=fake)
        result = await client.edit_message("m1", "corrected", part_index=2)

        self.assertEqual(result, {"id": "m1"})
        self.assertEqual(fake.calls[0]["method"], "PATCH")
        self.assertTrue(fake.calls[0]["url"].endswith("/messages/m1"))
        self.assertEqual(fake.calls[0]["json"], {"part_index": 2, "text": "corrected"})

    async def test_rich_operations_raise_api_errors(self):
        client = linq_api.LinqClient(
            "tok", client=_FakeAsyncClient([_FakeResponse(409, text="not delivered")])
        )

        with self.assertRaises(linq_api.LinqApiError) as raised:
            await client.update_imessage_app_card("card-1", layout={"caption": "Updated"})

        self.assertEqual(raised.exception.status, 409)

    async def test_custom_reaction_supports_operation_and_part_index(self):
        fake = _FakeAsyncClient([_FakeResponse(202)])
        client = linq_api.LinqClient("tok", client=fake)

        self.assertTrue(
            await client.send_reaction(
                "m1", "custom", custom_emoji="😍", operation="remove", part_index=1
            )
        )
        self.assertEqual(
            fake.calls[0]["json"],
            {"operation": "remove", "type": "custom", "custom_emoji": "😍", "part_index": 1},
        )

    async def test_poll_endpoints_use_official_envelopes(self):
        fake = _FakeAsyncClient(
            [
                _FakeResponse(202, json_data={"message_id": "poll-1"}),
                _FakeResponse(202, json_data={"message_id": "poll-1"}),
                _FakeResponse(202, json_data={"message_id": "poll-1"}),
                _FakeResponse(200, json_data={"message_id": "poll-1"}),
            ]
        )
        client = linq_api.LinqClient("tok", client=fake)

        await client.create_poll("c1", ["Tacos", "Sushi"], idempotency_key="poll-1")
        await client.add_poll_options("poll-1", ["Pizza"])
        await client.vote_poll("poll-1", "option-1", operation="remove")
        await client.get_poll("poll-1")

        self.assertEqual(
            fake.calls[0]["json"],
            {
                "poll": {
                    "options": [{"text": "Tacos"}, {"text": "Sushi"}],
                    "idempotency_key": "poll-1",
                }
            },
        )
        self.assertTrue(fake.calls[1]["url"].endswith("/messages/poll-1/poll/options"))
        self.assertEqual(fake.calls[2]["json"], {"option_id": "option-1", "operation": "remove"})
        self.assertTrue(fake.calls[3]["url"].endswith("/messages/poll-1/poll"))

    async def test_capability_location_and_voice_memo_endpoints(self):
        fake = _FakeAsyncClient(
            [
                _FakeResponse(200, json_data={"available": True}),
                _FakeResponse(200, json_data={"success": True}),
                _FakeResponse(200, json_data={"success": True, "data": {"features": []}}),
                _FakeResponse(202, json_data={"message": {"id": "voice-1"}}),
            ]
        )
        client = linq_api.LinqClient("tok", client=fake)

        await client.check_imessage_capability("a@example.com", from_phone_number="+1555")
        await client.request_location("c1")
        await client.get_location("c1")
        await client.send_voice_memo("c1", attachment_id="att-1")

        self.assertEqual(fake.calls[0]["json"], {"address": "a@example.com", "from": "+1555"})
        self.assertTrue(fake.calls[1]["url"].endswith("/chats/c1/location/request"))
        self.assertTrue(fake.calls[2]["url"].endswith("/chats/c1/location"))
        self.assertEqual(fake.calls[3]["json"], {"attachment_id": "att-1"})

    async def test_imessage_app_card_send_and_update(self):
        fake = _FakeAsyncClient(
            [
                _FakeResponse(202, json_data={"chat_id": "c1", "message": {"id": "card-1"}}),
                _FakeResponse(202, json_data={"message": {"id": "card-2"}}),
            ]
        )
        client = linq_api.LinqClient("tok", client=fake)
        app = {"name": "Example", "team_id": "A1B2C3D4E5", "bundle_id": "com.example.card"}
        layout = {"caption": "Example"}

        result = await client.send_imessage_app_card(
            "c1", app=app, layout=layout, interactive=False
        )
        await client.update_imessage_app_card("card-1", layout={"caption": "Updated"})

        self.assertEqual(result, {"message_id": "card-1", "chat_id": "c1"})
        self.assertEqual(
            fake.calls[0]["json"]["message"]["parts"],
            [{"type": "imessage_app", "app": app, "layout": layout, "interactive": False}],
        )
        self.assertTrue(fake.calls[1]["url"].endswith("/messages/card-1/update"))
        self.assertEqual(fake.calls[1]["json"], {"layout": {"caption": "Updated"}})


if __name__ == "__main__":
    unittest.main()
