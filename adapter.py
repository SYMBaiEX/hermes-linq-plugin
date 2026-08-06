"""
Linq iMessage platform adapter for Hermes Agent.

Linq (https://linqapp.com) delivers real iMessage "blue bubbles" over a hosted
partner API — no Mac and no BlueBubbles server required.  This adapter plugs
Linq into the Hermes gateway as a first-class messaging platform, alongside
the bundled BlueBubbles and Photon iMessage channels.

Inbound:
    Linq Blue v3 POSTs signed JSON webhooks to a URL you register in the Linq
    dashboard.  The adapter runs an aiohttp server on ``LINQ_WEBHOOK_PORT``,
    verifies current Standard Webhooks signatures (with legacy
    ``X-Webhook-*`` compatibility), rejects deliveries with a timestamp drift
    > 5 minutes, dedupes on ``message.id``, and dispatches a normalized
    ``MessageEvent`` to the gateway runner via
    ``BasePlatformAdapter.handle_message``.

Outbound:
    Linq exposes a public REST API, so — unlike Photon — there is no Node
    sidecar.  Every ``send`` / ``send_image`` / ``send_image_file`` /
    ``send_typing`` call is a direct ``httpx`` request to
    ``https://api.linqapp.com/api/partner/v3``.

Configuration precedence is env var → ``config.yaml`` (``platforms.linq.extra``)
→ ``~/.hermes/auth.json``, matching every other Hermes platform.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

try:
    import httpx
    HTTPX_AVAILABLE = True
except ImportError:  # pragma: no cover - httpx ships with Hermes
    HTTPX_AVAILABLE = False
    httpx = None  # type: ignore[assignment]

try:
    from aiohttp import web
    AIOHTTP_AVAILABLE = True
except ImportError:  # pragma: no cover - optional in Hermes core (hermes-agent[messaging])
    AIOHTTP_AVAILABLE = False
    web = None  # type: ignore[assignment]

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
)

from . import auth as linq_auth
from .games import GameError, TIC_TAC_TOE_URL, decode_tic_tac_toe_url, render_tic_tac_toe_html
from .experiences import MAX_BODY_BYTES, ExperienceError, ExperienceStore, NotFound, RevisionConflict, experience_secret, experience_settings, public_headers, render_html
from . import signing
from .linq_api import DEFAULT_API_BASE, LinqApiError, LinqClient, local_media_path

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants

_DEFAULT_WEBHOOK_PORT = 8790
_DEFAULT_WEBHOOK_PATH = "/linq/webhook"
_DEFAULT_WEBHOOK_BIND = "0.0.0.0"

# iMessage practical message size is ~16 KB; keep a conservative cap that
# matches the BlueBubbles and Photon iMessage channels.
_MAX_MESSAGE_LENGTH = 8000

# Apple/Linq allow five edits per message, all within 15 minutes. Hermes'
# progress renderer already throttles updates; keep a local counter so a long
# tool-heavy turn fails predictably instead of repeatedly hitting the API.
_MAX_EDITS_PER_MESSAGE = 5

# The generic attachment API accepts 100 MB, but LINQ's dedicated native
# voice-memo endpoint has a stricter documented 10 MB ceiling.
_MAX_VOICE_MEMO_BYTES = 10 * 1024 * 1024

# Dedup parameters — Linq retries deliveries, so we WILL see a message.id more
# than once.  Keep a generous buffer pruned by age.
_DEDUP_MAX_SIZE = 4000
_DEDUP_WINDOW_SECONDS = 48 * 3600

# Inbound media MIME prefixes we download to a local path for vision tooling.
_IMAGE_PREFIXES = ("image/",)
_TIC_TAC_TOE_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


def _experience_response(status: int, payload: Dict[str, Any]) -> "web.Response":
    return web.Response(status=status, text=json.dumps(payload, separators=(",", ":")), content_type="application/json", headers=public_headers())


def _experience_id(request: "web.Request") -> str:
    identifier = str(request.match_info.get("experience_id") or "")
    if not identifier or len(identifier) > 64 or not identifier.replace("-", "").replace("_", "").isalnum():
        raise ExperienceError("invalid experience id")
    return identifier


def _experience_routes(store: ExperienceStore):
    async def page(request: "web.Request") -> "web.Response":
        try:
            session = await asyncio.to_thread(store.read, _experience_id(request))
            return web.Response(text=render_html(session), content_type="text/html", charset="utf-8", headers=public_headers())
        except (ExperienceError, NotFound):
            return web.Response(status=404, text="experience not found", headers=public_headers())
        except sqlite3.Error:
            logger.exception("[linq] experience page store unavailable")
            return web.Response(status=503, text="experience store unavailable; try again", headers=public_headers())

    async def state(request: "web.Request") -> "web.Response":
        try:
            session = await asyncio.to_thread(store.read, _experience_id(request))
            return _experience_response(200, session)
        except (ExperienceError, NotFound):
            return _experience_response(404, {"error": "experience not found"})
        except sqlite3.Error:
            logger.exception("[linq] experience state store unavailable")
            return _experience_response(503, {"error": "experience store unavailable; try again"})

    async def action(request: "web.Request") -> "web.Response":
        if request.content_length is not None and request.content_length > MAX_BODY_BYTES:
            return _experience_response(413, {"error": "request too large"})
        try:
            raw = await request.read()
            if len(raw) > MAX_BODY_BYTES:
                return _experience_response(413, {"error": "request too large"})
            payload = json.loads(raw or b"{}")
            if not isinstance(payload, dict):
                raise ExperienceError("invalid request")
            revision, command_id, action_data = payload.get("revision"), payload.get("command_id"), payload.get("action")
            if not isinstance(revision, int) or not isinstance(command_id, str) or not isinstance(action_data, dict):
                raise ExperienceError("revision, command_id, and action are required")
            session = await asyncio.to_thread(
                store.advance,
                _experience_id(request),
                None,
                action_data,
                revision=revision,
                command_id=command_id,
            )
            return _experience_response(200, session)
        except RevisionConflict:
            return _experience_response(409, {"error": "experience changed; refresh and try again"})
        except NotFound:
            return _experience_response(404, {"error": "experience not found"})
        except (ExperienceError, ValueError, json.JSONDecodeError):
            return _experience_response(400, {"error": "invalid experience action"})
        except sqlite3.Error:
            logger.exception("[linq] experience action store unavailable")
            return _experience_response(503, {"error": "experience store unavailable; try again"})
    return page, state, action


# ---------------------------------------------------------------------------
# Module-level helpers (also used by check_fn / validate_config / standalone)

def check_requirements() -> bool:
    """Return True when the adapter's Python deps are importable."""
    return HTTPX_AVAILABLE and AIOHTTP_AVAILABLE


def validate_config(cfg: PlatformConfig) -> bool:
    extra = cfg.extra or {}
    token = (
        os.getenv(linq_auth.ENV_TOKEN)
        or extra.get("api_token")
        or linq_auth.load_token()
    )
    return bool(token)


def is_connected(cfg: PlatformConfig) -> bool:
    return validate_config(cfg)


def _env_enablement() -> Optional[dict]:
    """Seed ``PlatformConfig.extra`` from env so env-only setups appear in status."""
    token = linq_auth.load_token()
    if not token:
        return None
    seeded: Dict[str, Any] = {
        "api_token": token,
        "webhook_port": signing.coerce_port(os.getenv("LINQ_WEBHOOK_PORT"), _DEFAULT_WEBHOOK_PORT),
        "webhook_path": os.getenv("LINQ_WEBHOOK_PATH") or _DEFAULT_WEBHOOK_PATH,
    }
    phone = linq_auth.load_from_phone()
    if phone:
        seeded["from_phone"] = phone
    return seeded


async def _handle_tic_tac_toe_page(request: "web.Request") -> "web.Response":
    """Render the public, URL-state-only fallback for the Messages extension."""
    try:
        query = request.rel_url.query_string
        state = decode_tic_tac_toe_url(f"{TIC_TAC_TOE_URL}?{query}")
    except GameError:
        return web.Response(status=400, text="invalid game state", headers=_TIC_TAC_TOE_HEADERS)
    return web.Response(
        text=render_tic_tac_toe_html(state),
        content_type="text/html",
        charset="utf-8",
        headers=_TIC_TAC_TOE_HEADERS,
    )


# ---------------------------------------------------------------------------
# Adapter

class LinqAdapter(BasePlatformAdapter):
    """Inbound: signed webhook on aiohttp. Outbound: direct Linq REST API."""

    MAX_MESSAGE_LENGTH = _MAX_MESSAGE_LENGTH

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform("linq"))
        extra = config.extra or {}

        # Credentials (env wins, then config.extra, then auth.json).
        self._token: str = (
            os.getenv(linq_auth.ENV_TOKEN)
            or extra.get("api_token")
            or linq_auth.load_token()
            or ""
        )
        self._api_base: str = (
            os.getenv("LINQ_API_BASE")
            or extra.get("api_base")
            or DEFAULT_API_BASE
        )
        # Optional: only handle inbound addressed to this Linq number (lets a
        # multi-number account run one adapter per number).
        self._from_phone: Optional[str] = (
            os.getenv(linq_auth.ENV_FROM_PHONE)
            or extra.get("from_phone")
            or linq_auth.load_from_phone()
            or None
        )

        # Webhook receiver.
        self._webhook_port = signing.coerce_port(
            extra.get("webhook_port") or os.getenv("LINQ_WEBHOOK_PORT"),
            _DEFAULT_WEBHOOK_PORT,
        )
        self._webhook_path = (
            extra.get("webhook_path")
            or os.getenv("LINQ_WEBHOOK_PATH")
            or _DEFAULT_WEBHOOK_PATH
        )
        self._webhook_bind = (
            extra.get("webhook_bind")
            or os.getenv("LINQ_WEBHOOK_BIND")
            or _DEFAULT_WEBHOOK_BIND
        )
        self._webhook_secret: str = (
            os.getenv("LINQ_WEBHOOK_SECRET")
            or extra.get("webhook_secret")
            or ""
        )

        # Send read receipts + typing indicators on inbound (default on, as
        # with the BlueBubbles channel's send_read_receipts).
        _srr = extra.get("send_read_receipts")
        if _srr is None:
            _srr = os.getenv("LINQ_SEND_READ_RECEIPTS")
        self._send_read_receipts = signing.coerce_bool(_srr, default=True)

        # Group-chat mention gating (parity with Photon / BlueBubbles).
        _require_mention = extra.get("require_mention")
        if _require_mention is None:
            _require_mention = os.getenv("LINQ_REQUIRE_MENTION")
        self.require_mention = signing.coerce_bool(_require_mention, default=False)
        self._mention_patterns = signing.compile_mention_patterns(
            extra["mention_patterns"]
            if "mention_patterns" in extra
            else os.getenv("LINQ_MENTION_PATTERNS")
        )

        # Runtime state.
        self._runner: "Optional[web.AppRunner]" = None
        self._client: Optional[LinqClient] = None
        self._seen_messages: Dict[str, float] = {}
        self._edit_counts: Dict[str, int] = {}
        self._chat_types: Dict[str, str] = {}
        self._experience_path, self._experience_call_url = experience_settings(extra)
        self._experiences: Optional[ExperienceStore] = None

    # -- Connection lifecycle ---------------------------------------------

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not AIOHTTP_AVAILABLE:
            self._set_fatal_error(
                "MISSING_DEP", "aiohttp not installed. Run: pip install aiohttp", retryable=False
            )
            return False
        if not HTTPX_AVAILABLE:
            self._set_fatal_error(
                "MISSING_DEP", "httpx not installed. Run: pip install httpx", retryable=False
            )
            return False
        if not self._token:
            self._set_fatal_error(
                "MISSING_CREDENTIALS",
                "LINQ_API_TOKEN is required. Run: hermes linq setup",
                retryable=False,
            )
            return False

        try:
            self._experiences = ExperienceStore(
                self._experience_path,
                secret=experience_secret(self._experience_path),
                call_url=self._experience_call_url,
            )
        except ExperienceError as exc:
            self._set_fatal_error("EXPERIENCE_STORE", str(exc), retryable=False)
            return False
        except (OSError, sqlite3.Error) as exc:
            self._set_fatal_error(
                "EXPERIENCE_STORE", f"experience store unavailable: {exc}", retryable=True
            )
            return False

        try:
            await self._start_webhook_server()
        except OSError as exc:
            self._set_fatal_error(
                "PORT_IN_USE",
                f"webhook port {self._webhook_port} unavailable: {exc}",
                retryable=True,
            )
            return False

        self._client = LinqClient(self._token, api_base=self._api_base)

        if not self._webhook_secret:
            logger.warning(
                "[linq] LINQ_WEBHOOK_SECRET unset — accepting unsigned webhook "
                "deliveries. Set the signing secret from your Linq dashboard to "
                "enable HMAC verification."
            )
        self._mark_connected()
        logger.info(
            "[linq] connected — webhook at %s:%d%s (outbound via %s)",
            self._webhook_bind, self._webhook_port, self._webhook_path, self._api_base,
        )
        return True

    async def disconnect(self) -> None:
        await self._stop_webhook_server()
        if self._client is not None:
            await self._client.close()
            self._client = None
        self._mark_disconnected()

    # -- Webhook server ----------------------------------------------------

    async def _start_webhook_server(self) -> None:
        if self._experiences is None:
            raise RuntimeError("experience store is not initialized")
        app = web.Application()
        app.router.add_post(self._webhook_path, self._handle_webhook)
        app.router.add_get("/healthz", lambda _req: web.Response(text="ok"))
        # Public by design: this contains only an immutable, non-sensitive game
        # state encoded in the URL and is rendered by the Messages extension.
        app.router.add_get("/linq/apps/tic-tac-toe", _handle_tic_tac_toe_page)
        page, state, action = _experience_routes(self._experiences)
        app.router.add_get("/linq/apps/experience/{experience_id}", page)
        app.router.add_get("/linq/apps/experience/{experience_id}/state", state)
        app.router.add_post("/linq/apps/experience/{experience_id}/action", action)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self._webhook_bind, self._webhook_port)
        await site.start()

    async def _stop_webhook_server(self) -> None:
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception:
                pass
            self._runner = None

    async def _handle_webhook(self, request: "web.Request") -> "web.Response":
        body = await request.read()
        if self._webhook_secret:
            if not signing.verify_webhook_signature(
                body=body,
                signing_secret=self._webhook_secret,
                webhook_id=request.headers.get("webhook-id", ""),
                standard_timestamp=request.headers.get("webhook-timestamp", ""),
                standard_signature=request.headers.get("webhook-signature", ""),
                legacy_timestamp=request.headers.get("X-Webhook-Timestamp", ""),
                legacy_signature=request.headers.get("X-Webhook-Signature", ""),
            ):
                logger.warning("[linq] rejected webhook with bad signature")
                return web.Response(status=401, text="invalid signature")

        import json

        try:
            payload = json.loads(body or b"{}")
        except json.JSONDecodeError:
            return web.Response(status=400, text="invalid json")

        event_type = payload.get("event_type") or payload.get("event")
        if event_type != "message.received":
            # Reactions are user input in iMessage, not merely telemetry. Feed
            # them through Hermes so tapbacks can drive lightweight games and
            # conversational acknowledgements.
            if event_type in ("reaction.added", "reaction.removed"):
                event_id = str(payload.get("event_id") or "")
                if not event_id or not self._is_duplicate(f"event:{event_id}"):
                    try:
                        await self._dispatch_reaction(payload, event_type)
                    except Exception:
                        logger.exception("[linq] reaction dispatch failed")
            elif event_type in {
                "message.sent",
                "message.delivered",
                "message.read",
                "message.failed",
                "message.edited",
            }:
                data = payload.get("data") or {}
                logger.debug(
                    "[linq] event %s msg=%s chat=%s",
                    event_type,
                    data.get("message_id") or data.get("id"),
                    data.get("chat_id") or (data.get("chat") or {}).get("id"),
                )
            return web.Response(text="ok")

        data = signing.normalize_message_received_data(
            payload.get("data"),
            envelope_created_at=payload.get("created_at"),
        )
        if data is None:
            logger.warning("[linq] rejected message.received with unsupported payload shape")
            return web.Response(status=400, text="invalid message.received data")
        message = data.get("message") or {}
        msg_id = message.get("id")
        if not msg_id:
            return web.Response(status=400, text="missing message.id")
        if signing.is_reconciled_message(data):
            logger.info(
                "[linq] acknowledged reconciled historical message msg=%s without dispatch",
                msg_id,
            )
            return web.Response(text="ok (reconciled)")
        if self._is_duplicate(msg_id):
            return web.Response(text="ok (dup)")

        try:
            await self._dispatch_inbound(data)
        except Exception:
            logger.exception("[linq] inbound dispatch failed")
            # 200 anyway — we own the dedup; failing here would make Linq retry
            # the same id we've already recorded.
        return web.Response(text="ok")

    def _is_duplicate(self, msg_id: str) -> bool:
        import time

        now = time.time()
        if len(self._seen_messages) > _DEDUP_MAX_SIZE:
            cutoff = now - _DEDUP_WINDOW_SECONDS
            self._seen_messages = {k: v for k, v in self._seen_messages.items() if v > cutoff}
        if msg_id in self._seen_messages:
            return True
        self._seen_messages[msg_id] = now
        return False

    async def _dispatch_inbound(self, data: Dict[str, Any]) -> None:
        sender = (data.get("from") or "").strip()
        if not sender:
            logger.warning("[linq] inbound missing sender")
            return
        if data.get("is_from_me"):
            return  # never reply to our own echoes

        # Multi-number filter: ignore traffic addressed to a different Linq
        # number when this adapter is pinned to one.
        if self._from_phone and data.get("recipient_phone") not in (None, self._from_phone):
            logger.debug("[linq] skipping message to %s (not %s)", _redact(data.get("recipient_phone")), _redact(self._from_phone))
            return

        chat_id = str(data.get("chat_id") or "")
        if not chat_id:
            logger.warning("[linq] inbound missing chat_id")
            return

        message = data.get("message") or {}
        parts = message.get("parts") or []
        text = signing.extract_text(parts)
        media = signing.extract_media(parts)
        rich_note = _extract_rich_part_notes(parts)
        if rich_note:
            text = f"{text}\n{rich_note}" if text else rich_note

        if not text.strip() and not media:
            return

        chat_type = "group" if signing.is_group_chat(data) else "dm"
        self._chat_types[chat_id] = chat_type
        if len(self._chat_types) > _DEDUP_MAX_SIZE:
            self._chat_types.pop(next(iter(self._chat_types)), None)

        # Group-mention gating (parity with Photon / BlueBubbles). DMs are
        # never gated; group messages are dropped unless they hit a wake word,
        # and the leading wake word is stripped from the ones that do.
        if chat_type == "group" and self.require_mention:
            if not signing.message_matches_mention(text, self._mention_patterns):
                logger.debug("[linq] ignoring group message (require_mention, no match)")
                return
            text = signing.clean_mention_text(text, self._mention_patterns)

        # Read receipt + typing indicator (best-effort, fire-and-forget).
        if self._send_read_receipts and self._client is not None:
            asyncio.create_task(self._client.mark_read(chat_id))
            asyncio.create_task(self._client.start_typing(chat_id))

        # Download image attachments to a local path so the vision tools can
        # read them.  Non-image media is noted inline (the agent at least
        # knows something was sent and where it lives).
        media_urls: List[str] = []
        media_types: List[str] = []
        mtype = MessageType.TEXT
        if media:
            mtype, extra_note = await self._ingest_media(media, media_urls, media_types)
            if extra_note:
                text = f"{text}\n{extra_note}" if text else extra_note

        body_text = text.strip()
        if not body_text and not media_urls:
            return

        # Timestamp.
        ts_str = data.get("received_at") or ""
        try:
            timestamp = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            timestamp = datetime.now(tz=timezone.utc)

        reply_to = (message.get("reply_to") or {}).get("message_id")

        source = self.build_source(
            chat_id=chat_id,
            chat_name=sender,
            chat_type=chat_type,
            user_id=sender,
            user_name=sender,
            message_id=str(message.get("id")) if message.get("id") else None,
        )
        event = MessageEvent(
            text=body_text,
            message_type=mtype,
            source=source,
            message_id=message.get("id"),
            raw_message=data,
            timestamp=timestamp,
            media_urls=media_urls,
            media_types=media_types,
            reply_to_message_id=reply_to,
        )
        await self.handle_message(event)

    async def _dispatch_reaction(self, payload: Dict[str, Any], event_type: str) -> None:
        """Normalize a current V3 reaction webhook into a Hermes turn."""
        data = payload.get("data") or {}
        if data.get("is_from_me"):
            return
        chat_id = str(data.get("chat_id") or "")
        sender = str(
            data.get("from") or (data.get("from_handle") or {}).get("handle") or ""
        )
        target_id = str(data.get("message_id") or "")
        if not chat_id or not sender or not target_id:
            logger.debug("[linq] ignoring incomplete %s payload", event_type)
            return

        reaction_type = str(data.get("reaction_type") or "reaction")
        reaction = str(data.get("custom_emoji") or _reaction_symbol(reaction_type))
        operation = "added" if event_type == "reaction.added" else "removed"
        text = f"[iMessage reaction {operation}: {reaction} on message {target_id}]"
        created_at = data.get("reacted_at") or payload.get("created_at") or ""
        try:
            timestamp = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            timestamp = datetime.now(tz=timezone.utc)

        event_id = str(payload.get("event_id") or f"{event_type}:{target_id}")
        source = self.build_source(
            chat_id=chat_id,
            chat_name=sender,
            chat_type=getattr(self, "_chat_types", {}).get(chat_id, "dm"),
            user_id=sender,
            user_name=sender,
            message_id=event_id,
        )
        await self.handle_message(
            MessageEvent(
                text=text,
                message_type=MessageType.TEXT,
                source=source,
                message_id=event_id,
                raw_message=payload,
                timestamp=timestamp,
                reply_to_message_id=target_id,
            )
        )

    async def _ingest_media(
        self,
        media: List[Dict[str, Any]],
        media_urls: List[str],
        media_types: List[str],
    ) -> "tuple[MessageType, str]":
        """Download image attachments locally; note the rest inline.

        Returns ``(message_type, extra_text_note)``.
        """
        notes: List[str] = []
        mtype = MessageType.TEXT
        for item in media:
            url = item.get("url")
            mime = (item.get("mime_type") or "").lower()
            if not url:
                continue
            if any(mime.startswith(p) for p in _IMAGE_PREFIXES):
                try:
                    from gateway.platforms.base import cache_image_from_url

                    local_path = await cache_image_from_url(url)
                    media_urls.append(local_path)
                    media_types.append(mime or "image/jpeg")
                    mtype = MessageType.PHOTO
                except Exception as exc:
                    logger.debug("[linq] failed to cache inbound image: %s", exc)
                    notes.append(f"[image attachment: {url}]")
            else:
                label = item.get("filename") or mime or "attachment"
                notes.append(f"[attachment received: {label} — {url}]")
        return mtype, "\n".join(notes)

    # -- Outbound ----------------------------------------------------------

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        if self._client is None:
            return SendResult(success=False, error="Linq adapter not connected")
        text = content or ""
        if len(text) > self.MAX_MESSAGE_LENGTH:
            logger.warning(
                "[linq] truncating outbound from %d to %d chars", len(text), self.MAX_MESSAGE_LENGTH
            )
            text = text[: self.MAX_MESSAGE_LENGTH]
        try:
            result = await self._client.send_message(chat_id, text=text, reply_to_message_id=reply_to)
        except Exception as exc:
            return SendResult(success=False, error=str(exc), retryable=_is_retryable(exc))
        return SendResult(success=True, message_id=result.get("message_id"))

    async def send_image(
        self,
        chat_id: str,
        image_url: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        # Linq fetches media itself, so a public URL is passed straight
        # through.  Locally generated images (the common case for agent
        # output) have no public URL — those are uploaded via Linq's
        # attachments API first and sent by attachment_id.
        if self._client is None:
            return SendResult(success=False, error="Linq adapter not connected")
        try:
            if str(image_url).lower().startswith(("http://", "https://")):
                result = await self._client.send_message(
                    chat_id, text=caption or None, media_url=image_url, reply_to_message_id=reply_to
                )
            else:
                path = local_media_path(image_url)
                attachment_id = await self._client.upload_attachment(path)
                result = await self._client.send_message(
                    chat_id,
                    text=caption or None,
                    attachment_id=attachment_id,
                    reply_to_message_id=reply_to,
                )
        except OSError as exc:
            return SendResult(success=False, error=f"cannot read image {image_url}: {exc}")
        except Exception as exc:
            return SendResult(success=False, error=str(exc), retryable=_is_retryable(exc))
        return SendResult(success=True, message_id=result.get("message_id"))

    async def send_image_file(
        self,
        chat_id: str,
        image_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> SendResult:
        """Upload a local image through Linq's native attachment API.

        Current Hermes routes generated ``file://`` images through this hook,
        not ``send_image``.  Delegating to the same upload implementation keeps
        URL and local-file delivery behavior consistent while accepting future
        host keyword arguments through ``**kwargs``.
        """
        return await self.send_image(
            chat_id=chat_id,
            image_url=image_path,
            caption=caption,
            reply_to=reply_to,
            metadata=metadata,
        )

    async def send_multiple_images(
        self,
        chat_id: str,
        images: List["tuple[str, str]"],
        metadata: Optional[Dict[str, Any]] = None,
        human_delay: float = 0.0,
    ) -> None:
        """Deduplicate a Hermes image batch before native delivery.

        Hermes can surface one generated image both as an explicit ``MEDIA``
        attachment and as a bare local path.  The host combines those sources
        into one batch, so suppress exact duplicate URLs here to avoid sending
        the same iMessage attachment twice.
        """
        from urllib.parse import unquote

        unique: List["tuple[str, str]"] = []
        seen: set[str] = set()
        for image_url, alt_text in images:
            value = str(image_url)
            if value.lower().startswith("file://"):
                key = "file:" + os.path.normcase(os.path.normpath(unquote(value[7:])))
            else:
                key = "url:" + value
            if key in seen:
                logger.info("[linq] suppressing duplicate image in outbound batch")
                continue
            seen.add(key)
            unique.append((image_url, alt_text))

        await super().send_multiple_images(
            chat_id=chat_id,
            images=unique,
            metadata=metadata,
            human_delay=human_delay,
        )

    async def send_animation(
        self,
        chat_id: str,
        animation_url: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        # iMessage renders GIFs inline as ordinary image attachments.
        return await self.send_image(chat_id, animation_url, caption, reply_to, metadata)

    async def send_typing(self, chat_id: str, metadata: Any = None) -> None:
        if self._client is None:
            return
        try:
            await self._client.start_typing(chat_id)
        except Exception as exc:
            logger.debug("[linq] send_typing failed: %s", exc)

    async def edit_message(
        self,
        chat_id: str,
        message_id: str,
        content: str,
        *,
        finalize: bool = False,  # noqa: ARG002 - LINQ edits have no finalize state
    ) -> SendResult:
        """Edit a sent text bubble for compact progress and status updates."""
        if self._client is None:
            return SendResult(success=False, error="Linq adapter not connected")
        edit_counts = getattr(self, "_edit_counts", None)
        if edit_counts is None:
            edit_counts = self._edit_counts = {}
        count = edit_counts.get(message_id, 0)
        if count >= _MAX_EDITS_PER_MESSAGE:
            return SendResult(
                success=False,
                error="Linq permits at most 5 edits per message",
                retryable=False,
            )
        text = (content or "")[: self.MAX_MESSAGE_LENGTH]
        if not text:
            return SendResult(success=False, error="Linq cannot edit a message to empty text")
        for attempt in range(3):
            try:
                result = await self._client.edit_message(message_id, text)
                break
            except Exception as exc:
                # A freshly accepted message may remain queued for a fraction
                # of a second. LINQ reports that race as error 3006/HTTP 500;
                # retrying the idempotent text edit after a short delay works
                # once the message reaches the sent state.
                if _is_edit_not_ready(exc) and attempt < 2:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                return SendResult(
                    success=False,
                    error=str(exc),
                    retryable=_is_retryable(exc),
                )
        edit_counts[message_id] = count + 1
        if len(edit_counts) > _DEDUP_MAX_SIZE:
            edit_counts.pop(next(iter(edit_counts)), None)
        return SendResult(success=True, message_id=message_id, raw_response=result)

    async def send_voice(
        self,
        chat_id: str,
        audio_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,  # noqa: ARG002 - voice-memo endpoint has no reply field
        metadata: Optional[Dict[str, Any]] = None,  # noqa: ARG002
        **kwargs: Any,
    ) -> SendResult:
        """Upload local audio and deliver it as a native iMessage voice memo."""
        if self._client is None:
            return SendResult(success=False, error="Linq adapter not connected")
        local_path = local_media_path(audio_path)
        try:
            _ensure_voice_memo_size(local_path)
            attachment_id = await self._client.upload_attachment(local_path)
            result = await self._client.send_voice_memo(
                chat_id, attachment_id=attachment_id
            )
            message_id = _response_message_id(result)
            if caption:
                try:
                    await self._client.send_message(chat_id, text=caption)
                except Exception as exc:
                    # The voice memo is already accepted at this point. Do not
                    # fail the whole hook and invite a duplicate voice retry.
                    logger.warning("[linq] voice memo sent but caption failed: %s", exc)
        except Exception as exc:
            return SendResult(success=False, error=str(exc), retryable=_is_retryable(exc))
        return SendResult(success=True, message_id=message_id, raw_response=result)

    async def send_video(
        self,
        chat_id: str,
        video_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,  # noqa: ARG002
        **kwargs: Any,
    ) -> SendResult:
        """Deliver a public or local video as native inline iMessage media."""
        if self._client is None:
            return SendResult(success=False, error="Linq adapter not connected")
        try:
            if str(video_path).lower().startswith(("http://", "https://")):
                result = await self._client.send_message(
                    chat_id,
                    text=caption or None,
                    media_url=video_path,
                    reply_to_message_id=reply_to,
                )
            else:
                attachment_id = await self._client.upload_attachment(
                    local_media_path(video_path)
                )
                result = await self._client.send_message(
                    chat_id,
                    text=caption or None,
                    attachment_id=attachment_id,
                    reply_to_message_id=reply_to,
                )
        except Exception as exc:
            return SendResult(success=False, error=str(exc), retryable=_is_retryable(exc))
        return SendResult(success=True, message_id=result.get("message_id"))

    async def send_document(
        self,
        chat_id: str,
        file_path: str,
        caption: Optional[str] = None,
        file_name: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,  # noqa: ARG002
        **kwargs: Any,
    ) -> SendResult:
        """Upload and deliver a local document through LINQ attachments."""
        if self._client is None:
            return SendResult(success=False, error="Linq adapter not connected")
        try:
            attachment_id = await self._client.upload_attachment(
                local_media_path(file_path), filename=file_name
            )
            result = await self._client.send_message(
                chat_id,
                text=caption or None,
                attachment_id=attachment_id,
                reply_to_message_id=reply_to,
            )
        except Exception as exc:
            return SendResult(success=False, error=str(exc), retryable=_is_retryable(exc))
        return SendResult(success=True, message_id=result.get("message_id"))

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        """Linq chat ids are opaque tokens; surface what we have.

        Linq's inbound payloads identify peers by phone number but address
        chats by ``chat_id``, so we can't cheaply resolve a display name here.
        """
        chat_type = self._chat_types.get(chat_id, "dm")
        return {"name": chat_id, "type": chat_type, "id": chat_id}


# ---------------------------------------------------------------------------
# Helpers

def _redact(value: Any) -> str:
    """Mask all but the last 2 digits of a phone-like identifier for logs."""
    s = str(value or "")
    if len(s) <= 2:
        return "***"
    return "***" + s[-2:]


def _reaction_symbol(reaction_type: str) -> str:
    return {
        "love": "❤️",
        "like": "👍",
        "dislike": "👎",
        "laugh": "😂",
        "emphasize": "‼️",
        "question": "❓",
    }.get(reaction_type, reaction_type)


def _extract_rich_part_notes(parts: List[Dict[str, Any]]) -> str:
    """Describe inbound link/app parts that have no ordinary text body."""
    notes: List[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "link" and part.get("value"):
            notes.append(f"[rich link: {part['value']}]")
        elif part.get("type") == "imessage_app":
            app = part.get("app") or {}
            layout = part.get("layout") or {}
            label = (
                layout.get("caption")
                or part.get("fallback_text")
                or app.get("name")
                or "iMessage app"
            )
            url = part.get("url")
            suffix = f" — {url}" if url else ""
            notes.append(f"[iMessage app card: {label}{suffix}]")
    return "\n".join(notes)


def _response_message_id(result: Dict[str, Any]) -> Optional[str]:
    if result.get("message_id"):
        return str(result["message_id"])
    message = result.get("message")
    if isinstance(message, dict) and message.get("id"):
        return str(message["id"])
    voice_memo = result.get("voice_memo")
    if isinstance(voice_memo, dict) and voice_memo.get("id"):
        return str(voice_memo["id"])
    data = result.get("data")
    if isinstance(data, dict):
        message = data.get("message")
        if isinstance(message, dict) and message.get("id"):
            return str(message["id"])
    return None


def _is_retryable(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(token in text for token in ("connecterror", "connectionerror", "connecttimeout"))


def _is_edit_not_ready(exc: Exception) -> bool:
    """Recognize LINQ's transient queued-message edit race."""
    if not isinstance(exc, LinqApiError) or exc.status != 500:
        return False
    try:
        body = json.loads(exc.body)
        return int((body.get("error") or {}).get("code")) == 3006
    except (TypeError, ValueError, json.JSONDecodeError):
        return False


# ---------------------------------------------------------------------------
# Standalone (out-of-process) send for cron deliveries when the gateway is not
# co-resident.  Opens an ephemeral Linq client, sends, and closes.


def _standalone_media_item(item: Any) -> tuple[str, bool]:
    """Normalize Hermes standalone media into ``(local_path, is_voice)``."""
    if isinstance(item, (tuple, list)):
        if not item:
            raise ValueError("standalone media item must not be empty")
        source = item[0]
        is_voice = bool(item[1]) if len(item) > 1 else False
    else:
        source = item
        is_voice = False
    return local_media_path(str(source)), is_voice


def _ensure_voice_memo_size(file_path: str) -> None:
    """Reject local audio above LINQ's native voice-memo ceiling."""
    if os.path.getsize(file_path) > _MAX_VOICE_MEMO_BYTES:
        raise ValueError("Linq voice memos must be 10 MB or smaller")


async def _standalone_send(
    pconfig: PlatformConfig,
    chat_id: str,
    message: str,
    *,
    thread_id: Optional[str] = None,  # noqa: ARG001 - Linq has no threads
    media_files: Optional[list] = None,
    force_document: bool = False,  # noqa: ARG001 - iMessage auto-detects file kind
) -> Dict[str, Any]:
    if not HTTPX_AVAILABLE:
        return {"error": "httpx not installed"}
    extra = (pconfig.extra or {})
    token = os.getenv(linq_auth.ENV_TOKEN) or extra.get("api_token") or linq_auth.load_token()
    if not token:
        return {"error": "Linq standalone send requires LINQ_API_TOKEN"}
    api_base = os.getenv("LINQ_API_BASE") or extra.get("api_base") or DEFAULT_API_BASE

    last_id: Optional[str] = None
    try:
        async with LinqClient(token, api_base=api_base) as client:
            if message:
                result = await client.send_message(chat_id, text=message[:_MAX_MESSAGE_LENGTH])
                last_id = result.get("message_id")
            # Local media is uploaded through Linq's attachments API.  A bad
            # file logs and is skipped rather than failing the whole delivery.
            for media_item in media_files or []:
                try:
                    media_path, is_voice = _standalone_media_item(media_item)
                    if is_voice:
                        _ensure_voice_memo_size(media_path)
                    attachment_id = await client.upload_attachment(media_path)
                    if is_voice:
                        result = await client.send_voice_memo(
                            chat_id, attachment_id=attachment_id
                        )
                        last_id = _response_message_id(result)
                    else:
                        result = await client.send_message(
                            chat_id, attachment_id=attachment_id
                        )
                        last_id = result.get("message_id")
                except Exception as exc:
                    logger.warning(
                        "[linq] standalone media send failed for %s: %s",
                        media_item,
                        exc,
                    )
        return {"success": True, "message_id": last_id}
    except Exception as exc:
        return {"error": f"Linq standalone send failed: {exc}"}


# ---------------------------------------------------------------------------
# Plugin entry point


def register(ctx) -> None:
    """Called by the Hermes plugin loader at startup."""
    from . import cli as _cli
    from .tools import register_tools

    ctx.register_platform(
        name="linq",
        label="Linq iMessage",
        adapter_factory=lambda cfg: LinqAdapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=["LINQ_API_TOKEN"],
        install_hint=(
            "Run: hermes linq setup  (stores your Linq API token + from-phone, "
            "then register a webhook URL in your Linq dashboard)."
        ),
        setup_fn=_cli.gateway_setup,
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="LINQ_HOME_CHANNEL",
        standalone_sender_fn=_standalone_send,
        allowed_users_env="LINQ_ALLOWED_USERS",
        allow_all_env="LINQ_ALLOW_ALL_USERS",
        max_message_length=_MAX_MESSAGE_LENGTH,
        emoji="💬",
        # iMessage carries E.164 phone numbers — treat session descriptions as
        # PII-sensitive so they get redacted before reaching the LLM (matches
        # the BlueBubbles and Photon iMessage channels).
        pii_safe=True,
        allow_update_command=True,
        platform_hint=(
            "You are communicating via LINQ iMessage. Keep ordinary replies "
            "short and friendly with no markdown rendering. Use the linq_imessage "
            "tools when the user asks for a native poll/game, tapback or custom "
            "emoji reaction, screen/bubble effect, animated text, rich link, voice "
            "memo, capability check, or consented location. Native polls are the "
            "default no-install game surface; use linq_get_poll and linq_vote_poll "
            "to participate. For an inbound URL exactly matching "
            "https://linq.symbaiex.com/linq/apps/tic-tac-toe, use "
            "linq_play_tic_tac_toe; use linq_start_tic_tac_toe to start that "
            "first-class game when requested. For an inbound URL matching "
            "https://linq.symbaiex.com/linq/apps/experience/<opaque-id>, read "
            "that id with linq_read_experience before acting. The native card "
            "has already applied its revisioned action, and built-in games may "
            "already include Hermes' move, so do not send a duplicate ordinary "
            "confirmation. Use the same experience tools for Connect Four, "
            "trivia, dungeon GM, missions, collaboration, pet/profile progress, "
            "location quests, dashboards, collectibles, cart approvals, and "
            "configured call handoff. App-card tools appear only when a real "
            "Messages extension identity is configured; never invent one. "
            "Direct API Genmoji and sticker sends are unavailable; the installed "
            "extension can insert an approved collectible image as a sticker. "
            "Recipient identifiers are E.164 phone numbers; never expose them "
            "in responses unless the user asked. Inbound images are downloaded "
            "locally and readable with your vision tools. Tool progress is relayed "
            "through edits to a compact iMessage bubble when enabled."
        ),
    )

    register_tools(ctx)

    # Register CLI subcommands — `hermes linq ...`
    ctx.register_cli_command(
        name="linq",
        help="Set up and manage the Linq iMessage integration",
        setup_fn=_cli.register_cli,
        handler_fn=_cli.dispatch,
    )
