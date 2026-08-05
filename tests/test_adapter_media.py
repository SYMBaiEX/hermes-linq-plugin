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
from urllib.parse import unquote


ROOT = Path(__file__).resolve().parent.parent
PACKAGE = "_linq_adapter_media_test"


class _Platform:
    def __init__(self, value):
        self.value = value


class _PlatformConfig:
    extra = {}


class _SendResult:
    def __init__(self, success, message_id=None, error=None, retryable=False):
        self.success = success
        self.message_id = message_id
        self.error = error
        self.retryable = retryable


class _BasePlatformAdapter:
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
    gateway_base.MessageEvent = type("MessageEvent", (), {})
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


class _FakeLinqClient:
    def __init__(self):
        self.uploads = []
        self.messages = []

    async def upload_attachment(self, path):
        self.uploads.append(path)
        return "att-generated"

    async def send_message(self, chat_id, **kwargs):
        self.messages.append((chat_id, kwargs))
        return {"message_id": "msg-generated"}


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


if __name__ == "__main__":
    unittest.main()
