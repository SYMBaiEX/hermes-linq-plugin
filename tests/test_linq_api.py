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


if __name__ == "__main__":
    unittest.main()
