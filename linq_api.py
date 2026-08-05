"""
Thin async client for the Linq Blue partner API (v3).

Unlike Photon — which has no public HTTP send endpoint and therefore needs a
Node ``spectrum-ts`` sidecar — Linq exposes a first-class REST API, so all
outbound traffic (text, media-by-URL, typing, read receipts, reactions) is a
direct ``httpx`` call from this process.  No sidecar, no Node dependency.

Endpoints (base: ``https://api.linqapp.com/api/partner/v3``)::

    POST /chats/{chat_id}/messages      send a message (text and/or media parts)
    PATCH /messages/{message_id}        edit a sent text message part
    POST /chats/{chat_id}/typing        start a typing indicator
    POST /chats/{chat_id}/read          mark the chat read
    POST /messages/{message_id}/reactions   add/remove a tapback
    POST /chats/{chat_id}/polls         create a native iMessage poll
    POST /attachments                   presign an upload for a local file
    GET  /phonenumbers                  list the account's Linq numbers (probe)

Auth is a bearer token (``LINQ_API_TOKEN``).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from urllib.parse import unquote, urlsplit
from typing import Any, Dict, List, Optional

try:
    import httpx
    HTTPX_AVAILABLE = True
except ImportError:  # pragma: no cover - httpx ships with Hermes
    HTTPX_AVAILABLE = False
    httpx = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

DEFAULT_API_BASE = "https://api.linqapp.com/api/partner/v3"
USER_AGENT = "Hermes-Linq/0.1"
_MAX_RETRIES = 2
_RETRY_DELAY_MS = 500

# Reactions Linq's tapback API understands.
REACTION_TYPES = ("love", "like", "dislike", "laugh", "emphasize", "question")

# Linq rejects attachment uploads above this documented limit.
_MAX_ATTACHMENT_BYTES = 100 * 1024 * 1024
_MAX_RICH_LINK_URL_LENGTH = 2048
_MAX_APP_CARD_DATA_URL_LENGTH = 16384


def _require_https_url(
    value: str, field: str, *, max_length: Optional[int] = None
) -> None:
    """Validate public URLs before sending them to LINQ."""
    if max_length is not None and len(value) > max_length:
        raise ValueError(f"{field} must be at most {max_length} characters")
    parsed = urlsplit(value)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(f"{field} must be a public HTTPS URL")


def _validate_imessage_app_url(value: str) -> None:
    """Validate LINQ's HTTPS-or-inline-data app-card URL contract."""
    if value.lower().startswith("data:"):
        if len(value) > _MAX_APP_CARD_DATA_URL_LENGTH:
            raise ValueError(
                "iMessage app-card data URL must be at most "
                f"{_MAX_APP_CARD_DATA_URL_LENGTH} characters"
            )
        return
    _require_https_url(value, "iMessage app-card URL", max_length=2048)


def local_media_path(source: str) -> str:
    """Convert a local ``file://`` URI into a native filesystem path.

    Generated media may arrive as a plain path or a file URI. File URIs can
    contain percent-encoded characters, a ``localhost`` authority, a Windows
    drive, or a UNC host, so slicing off the scheme is not sufficient.
    """
    value = str(source)
    parsed = urlsplit(value)
    if parsed.scheme.lower() != "file":
        return value

    path = unquote(parsed.path)
    host = unquote(parsed.netloc)
    if os.name == "nt":
        if host and host.lower() != "localhost":
            # Hermes currently constructs local image URIs as
            # ``file://`` + ``quote(windows_path)``.  That places the entire
            # encoded drive path in netloc rather than just ``C:``; accept
            # both that form and conventional ``file://C:/...`` URIs.
            if len(host) >= 2 and host[1] == ":":
                path = f"{host}{path}"
            else:
                path = f"//{host}{path}"
        elif len(path) >= 3 and path[0] == "/" and path[2] == ":":
            path = path[1:]
        return path.replace("/", "\\")

    if host and host.lower() != "localhost":
        return f"//{host}{path}"
    return path


class LinqApiError(RuntimeError):
    """Raised for non-2xx responses from the Linq API."""

    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        safe_body = re.sub(
            r"(?<!\w)\+?\d[\d\s().-]{7,}\d(?!\w)",
            "<redacted-phone>",
            body[:200],
        )
        super().__init__(f"Linq API error {status}: {safe_body}")


class LinqClient:
    """Async Linq partner API client.

    Holds its own ``httpx.AsyncClient`` so a single client can be shared
    across an adapter's lifetime; callers must ``await close()`` (or use it
    as an async context manager) when done.
    """

    def __init__(
        self,
        token: str,
        *,
        api_base: str = DEFAULT_API_BASE,
        timeout: float = 30.0,
        client: "Optional[httpx.AsyncClient]" = None,
    ) -> None:
        if not HTTPX_AVAILABLE:
            raise RuntimeError("httpx is required for the Linq client. Run: pip install httpx")
        self._token = token
        self._api_base = api_base.rstrip("/")
        self._timeout = timeout
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._owns_client = client is None

    async def __aenter__(self) -> "LinqClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def close(self) -> None:
        if self._owns_client:
            try:
                await self._client.aclose()
            except Exception:
                pass

    # -- internals --------------------------------------------------------

    def _headers(self, *, json_body: bool = True) -> Dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "User-Agent": USER_AGENT,
        }
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> "httpx.Response":
        url = f"{self._api_base}{path}"
        for attempt in range(_MAX_RETRIES + 1):
            resp = await self._client.request(
                method,
                url,
                headers=self._headers(json_body=json_body is not None),
                json=json_body,
            )
            # Honour 429 back-pressure with a bounded exponential backoff.
            if resp.status_code == 429 and attempt < _MAX_RETRIES:
                retry_after = 0.0
                try:
                    retry_after = float(resp.headers.get("retry-after") or 0)
                except ValueError:
                    retry_after = 0.0
                delay = retry_after if retry_after > 0 else (_RETRY_DELAY_MS / 1000) * (2 ** attempt)
                await asyncio.sleep(min(delay, 10.0))
                continue
            return resp
        return resp  # pragma: no cover - unreachable, last response returned above

    # -- outbound ---------------------------------------------------------

    async def send_message(
        self,
        chat_id: str,
        *,
        text: Optional[str] = None,
        media_url: Optional[str] = None,
        attachment_id: Optional[str] = None,
        link_url: Optional[str] = None,
        reply_to_message_id: Optional[str] = None,
        reply_to_part_index: Optional[int] = None,
        effect: Optional[Dict[str, str]] = None,
        text_decorations: Optional[List[Dict[str, Any]]] = None,
        preferred_service: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, str]:
        """Send a message to a Linq chat. Returns ``{"message_id", "chat_id"}``.

        ``effect``, ``text_decorations``, ``preferred_service``, and
        ``idempotency_key`` map directly to Linq V3's message content fields.
        Decorations apply to the single text part created by this convenience
        method; callers needing multiple independently decorated text parts
        should use the API directly.
        """
        if media_url:
            _require_https_url(media_url, "media_url", max_length=2048)
        if link_url:
            _require_https_url(
                link_url, "link_url", max_length=_MAX_RICH_LINK_URL_LENGTH
            )
        parts: List[Dict[str, Any]] = []
        if text:
            text_part: Dict[str, Any] = {"type": "text", "value": text}
            if text_decorations is not None:
                text_part["text_decorations"] = text_decorations
            parts.append(text_part)
        if media_url:
            parts.append({"type": "media", "url": media_url})
        if attachment_id:
            parts.append({"type": "media", "attachment_id": attachment_id})
        if link_url:
            parts.append({"type": "link", "value": link_url})
        if not parts:
            raise ValueError(
                "send_message requires text, media_url, attachment_id, or link_url"
            )
        if text_decorations is not None and not text:
            raise ValueError("text_decorations require text")
        if link_url and len(parts) != 1:
            raise ValueError("a rich link must be the message's only part")
        if reply_to_part_index is not None and reply_to_part_index < 0:
            raise ValueError("reply_to_part_index must be non-negative")

        message: Dict[str, Any] = {"parts": parts}
        if reply_to_message_id:
            message["reply_to"] = {"message_id": reply_to_message_id}
            if reply_to_part_index is not None:
                message["reply_to"]["part_index"] = reply_to_part_index
        elif reply_to_part_index is not None:
            raise ValueError("reply_to_part_index requires reply_to_message_id")
        if effect is not None:
            message["effect"] = effect
        if preferred_service is not None:
            message["preferred_service"] = preferred_service
        if idempotency_key is not None:
            message["idempotency_key"] = idempotency_key

        resp = await self._request(
            "POST",
            f"/chats/{_quote(chat_id)}/messages",
            json_body={"message": message},
        )
        if not resp.is_success:
            raise LinqApiError(resp.status_code, _safe_text(resp))
        data = _safe_json(resp)
        msg = data.get("message") if isinstance(data, dict) else None
        return {
            "message_id": (msg or {}).get("id", "unknown") if isinstance(msg, dict) else "unknown",
            "chat_id": data.get("chat_id", chat_id) if isinstance(data, dict) else chat_id,
        }

    async def edit_message(
        self, message_id: str, text: str, *, part_index: int = 0
    ) -> Dict[str, Any]:
        """Edit one text part of a sent message (Linq permits five edits in 15 minutes)."""
        if not text:
            raise ValueError("text must not be empty")
        if part_index < 0:
            raise ValueError("part_index must be non-negative")
        return await self._json_request(
            "PATCH",
            f"/messages/{_quote(message_id)}",
            json_body={"part_index": part_index, "text": text},
        )

    async def send_imessage_app_card(
        self,
        chat_id: str,
        *,
        app: Dict[str, Any],
        layout: Dict[str, Any],
        url: Optional[str] = None,
        fallback_text: Optional[str] = None,
        interactive: Optional[bool] = None,
    ) -> Dict[str, str]:
        """Send an iMessage app card, which must be the message's sole part."""
        if url is not None:
            _validate_imessage_app_url(url)
        if layout.get("image_url") is not None:
            _validate_imessage_app_url(str(layout["image_url"]))
        part: Dict[str, Any] = {"type": "imessage_app", "app": app, "layout": layout}
        if url is not None:
            part["url"] = url
        if fallback_text is not None:
            part["fallback_text"] = fallback_text
        if interactive is not None:
            part["interactive"] = interactive
        data = await self._json_request(
            "POST",
            f"/chats/{_quote(chat_id)}/messages",
            json_body={"message": {"parts": [part]}},
        )
        message = data.get("message") if isinstance(data.get("message"), dict) else {}
        return {
            "message_id": str(message.get("id", "unknown")),
            "chat_id": str(data.get("chat_id", chat_id)),
        }

    async def update_imessage_app_card(
        self,
        message_id: str,
        *,
        layout: Dict[str, Any],
        url: Optional[str] = None,
        fallback_text: Optional[str] = None,
        interactive: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Replace a delivered iMessage app card, returning its new message version."""
        if url is not None:
            _validate_imessage_app_url(url)
        if layout.get("image_url") is not None:
            _validate_imessage_app_url(str(layout["image_url"]))
        body: Dict[str, Any] = {"layout": layout}
        if url is not None:
            body["url"] = url
        if fallback_text is not None:
            body["fallback_text"] = fallback_text
        if interactive is not None:
            body["interactive"] = interactive
        return await self._json_request(
            "POST", f"/messages/{_quote(message_id)}/update", json_body=body
        )

    async def send_voice_memo(
        self,
        chat_id: str,
        *,
        voice_memo_url: Optional[str] = None,
        attachment_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Send native iMessage voice memo audio by HTTPS URL or attachment ID."""
        if bool(voice_memo_url) == bool(attachment_id):
            raise ValueError("provide exactly one of voice_memo_url or attachment_id")
        if voice_memo_url:
            _require_https_url(voice_memo_url, "voice_memo_url", max_length=2048)
        body = (
            {"voice_memo_url": voice_memo_url}
            if voice_memo_url
            else {"attachment_id": attachment_id}
        )
        return await self._json_request(
            "POST", f"/chats/{_quote(chat_id)}/voicememo", json_body=body
        )

    async def upload_attachment(
        self,
        file_path: str,
        *,
        filename: Optional[str] = None,
        content_type: Optional[str] = None,
    ) -> str:
        """Upload a local file via Linq's attachments API; return its ``attachment_id``.

        Linq's message endpoint has no multipart upload — media is sent either
        by public URL or by referencing a pre-uploaded attachment.  The upload
        flow is: ``POST /attachments`` with file metadata for a presigned URL,
        then PUT the raw bytes to that URL with the exact ``required_headers``
        from the response (the URL is signed over them).
        """
        import mimetypes
        file_size = os.path.getsize(file_path)
        if file_size > _MAX_ATTACHMENT_BYTES:
            raise LinqApiError(413, f"attachment exceeds Linq's 100MB limit: {file_path}")
        with open(file_path, "rb") as fh:
            blob = fh.read(_MAX_ATTACHMENT_BYTES + 1)
        if len(blob) > _MAX_ATTACHMENT_BYTES:
            raise LinqApiError(413, f"attachment exceeds Linq's 100MB limit: {file_path}")
        name = filename or os.path.basename(file_path) or "attachment"
        mime = content_type or mimetypes.guess_type(name)[0] or "application/octet-stream"

        resp = await self._request(
            "POST",
            "/attachments",
            json_body={"filename": name, "content_type": mime, "size_bytes": len(blob)},
        )
        if not resp.is_success:
            raise LinqApiError(resp.status_code, _safe_text(resp))
        data = _safe_json(resp)
        attachment_id = data.get("attachment_id")
        upload_url = data.get("upload_url")
        if not attachment_id or not upload_url:
            raise LinqApiError(resp.status_code, f"attachment create missing fields: {_safe_text(resp)}")

        # Presigned PUT — no bearer auth, and the returned headers must be
        # forwarded verbatim or the storage backend rejects the signature.
        required = data.get("required_headers")
        put = await self._client.request(
            str(data.get("http_method") or "PUT"),
            str(upload_url),
            headers={str(k): str(v) for k, v in required.items()} if isinstance(required, dict) else None,
            content=blob,
        )
        if not put.is_success:
            raise LinqApiError(put.status_code, _safe_text(put))
        return str(attachment_id)

    async def start_typing(self, chat_id: str) -> bool:
        return await self._fire_and_forget("POST", f"/chats/{_quote(chat_id)}/typing")

    async def stop_typing(self, chat_id: str) -> bool:
        return await self._fire_and_forget("DELETE", f"/chats/{_quote(chat_id)}/typing")

    async def mark_read(self, chat_id: str) -> bool:
        return await self._fire_and_forget("POST", f"/chats/{_quote(chat_id)}/read")

    async def send_reaction(
        self,
        message_id: str,
        reaction_type: str,
        *,
        operation: str = "add",
        custom_emoji: Optional[str] = None,
        part_index: Optional[int] = None,
    ) -> bool:
        if operation not in ("add", "remove"):
            raise ValueError("operation must be 'add' or 'remove'")
        if reaction_type == "custom":
            if not custom_emoji:
                raise ValueError("custom_emoji is required for custom reactions")
        elif reaction_type not in REACTION_TYPES:
            raise ValueError(f"unknown reaction type: {reaction_type}")
        if part_index is not None and part_index < 0:
            raise ValueError("part_index must be non-negative")
        body: Dict[str, Any] = {"operation": operation, "type": reaction_type}
        if custom_emoji is not None:
            body["custom_emoji"] = custom_emoji
        if part_index is not None:
            body["part_index"] = part_index
        return await self._fire_and_forget(
            "POST",
            f"/messages/{_quote(message_id)}/reactions",
            json_body=body,
        )

    async def create_poll(
        self, chat_id: str, options: List[str], *, idempotency_key: Optional[str] = None
    ) -> Dict[str, Any]:
        """Create an iMessage poll in an existing chat (at least two options)."""
        if len(options) < 2 or any(not option for option in options):
            raise ValueError("a poll requires at least two non-empty options")
        poll: Dict[str, Any] = {"options": [{"text": option} for option in options]}
        if idempotency_key is not None:
            poll["idempotency_key"] = idempotency_key
        return await self._json_request(
            "POST", f"/chats/{_quote(chat_id)}/polls", json_body={"poll": poll}
        )

    async def get_poll(self, message_id: str) -> Dict[str, Any]:
        """Get the current tally for a poll-definition message."""
        return await self._json_request("GET", f"/messages/{_quote(message_id)}/poll")

    async def add_poll_options(self, message_id: str, options: List[str]) -> Dict[str, Any]:
        """Append immutable options to an existing poll."""
        if not options or any(not option for option in options):
            raise ValueError("at least one non-empty poll option is required")
        return await self._json_request(
            "POST",
            f"/messages/{_quote(message_id)}/poll/options",
            json_body={"options": [{"text": option} for option in options]},
        )

    async def vote_poll(
        self, message_id: str, option_id: str, *, operation: str = "add"
    ) -> Dict[str, Any]:
        """Add or remove this line's vote for one poll option."""
        if operation not in ("add", "remove"):
            raise ValueError("operation must be 'add' or 'remove'")
        return await self._json_request(
            "POST",
            f"/messages/{_quote(message_id)}/poll/votes",
            json_body={"option_id": option_id, "operation": operation},
        )

    async def check_imessage_capability(
        self, address: str, *, from_phone_number: Optional[str] = None
    ) -> Dict[str, Any]:
        """Check whether a phone number or email address is reachable via iMessage."""
        body: Dict[str, Any] = {"address": address}
        if from_phone_number is not None:
            body["from"] = from_phone_number
        return await self._json_request(
            "POST", "/capability/check_imessage", json_body=body
        )

    async def request_location(self, chat_id: str) -> Dict[str, Any]:
        """Ask a 1:1 iMessage contact to begin sharing their location."""
        return await self._json_request(
            "POST", f"/chats/{_quote(chat_id)}/location/request"
        )

    async def get_location(self, chat_id: str) -> Dict[str, Any]:
        """Return the Linq GeoJSON location envelope for a chat."""
        return await self._json_request("GET", f"/chats/{_quote(chat_id)}/location")

    async def list_phone_numbers(self, *, timeout: Optional[float] = None) -> List[str]:
        """Return the account's Linq phone numbers (used by the connectivity probe)."""
        resp = await self._client.request(
            "GET",
            f"{self._api_base}/phonenumbers",
            headers=self._headers(json_body=False),
            timeout=timeout or self._timeout,
        )
        if not resp.is_success:
            raise LinqApiError(resp.status_code, _safe_text(resp))
        data = _safe_json(resp)
        numbers = (data or {}).get("phone_numbers") or []
        return [str(n.get("phone_number")) for n in numbers if isinstance(n, dict) and n.get("phone_number")]

    # -- side-effect helper ----------------------------------------------

    async def _fire_and_forget(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """POST/DELETE a side-effect call (typing/read/reaction); never raises."""
        try:
            resp = await self._request(method, path, json_body=json_body)
            return resp.is_success
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("[linq] %s %s failed: %s", method, path, exc)
            return False

    async def _json_request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute a request whose successful response is a JSON object (or 204)."""
        resp = await self._request(method, path, json_body=json_body)
        if not resp.is_success:
            raise LinqApiError(resp.status_code, _safe_text(resp))
        return _safe_json(resp)


def _quote(value: str) -> str:
    from urllib.parse import quote

    return quote(str(value), safe="")


def _safe_text(resp: "httpx.Response") -> str:
    try:
        return resp.text
    except Exception:
        return ""


def _safe_json(resp: "httpx.Response") -> Dict[str, Any]:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}
