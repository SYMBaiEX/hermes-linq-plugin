"""
Pure, dependency-free helpers for the Linq iMessage platform plugin.

This module deliberately imports **nothing** from the host Hermes package
(``gateway.*``) and nothing beyond the Python standard library.  Keeping the
webhook-signature verification, group-mention gating, and small parsing
helpers here means they can be unit-tested in isolation — ``adapter.py``
(which *does* import ``gateway.platforms.base``) only runs inside a real
Hermes runtime, but the security-critical bits below are testable anywhere.

Linq's current webhook protocol follows Standard Webhooks and signs::

    signature = base64( HMAC_SHA256(decoded_whsec, f"{id}.{timestamp}.{raw_body}") )

using the ``webhook-id``, ``webhook-timestamp``, and ``webhook-signature``
headers. Linq also sends its deprecated legacy headers on every delivery for
backwards compatibility. The legacy signature is::

    signature = hex( HMAC_SHA256(secret, f"{timestamp}.{raw_body}") )

delivered in the ``X-Webhook-Signature`` header alongside an
``X-Webhook-Timestamp`` (unix seconds) header.  This mirrors the scheme used
by the OpenClaw Linq channel plugin so a single Linq webhook secret verifies
against both runtimes.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
from datetime import datetime
from typing import Any, Optional

# Reject deliveries whose timestamp drifts more than this from now (replay
# protection).  Matches Photon/BlueBubbles' 5-minute window.
TIMESTAMP_DRIFT_SECONDS = 300

# Group-chat mention wake words.  When ``require_mention`` is enabled, group
# messages are ignored unless they match one of these — identical defaults to
# the Photon and BlueBubbles iMessage adapters so all three iMessage channels
# gate group chats the same way.
DEFAULT_MENTION_PATTERNS = [
    r"(?<![\w@])@?hermes\s+agent\b[,:\-]?",
    r"(?<![\w@])@?hermes\b[,:\-]?",
]


def coerce_port(value: Any, default: int) -> int:
    """Best-effort int coercion for port-like env/config values."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def coerce_bool(value: Any, default: bool = False) -> bool:
    """Parse the truthy strings Hermes accepts in env/config."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"true", "1", "yes", "on"}


def normalize_iso8601_timestamp(value: Any) -> "Optional[str]":
    """Return a stripped ISO-8601 timestamp string, or ``None`` if invalid."""
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate:
        return None
    try:
        parsed = datetime.fromisoformat(
            f"{candidate[:-1]}+00:00" if candidate.endswith("Z") else candidate
        )
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return candidate


def _nonempty_string(value: Any) -> "Optional[str]":
    """Return a stripped nonempty string, or ``None`` for invalid values."""
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def _valid_reply_to(value: Any) -> bool:
    """Validate Linq's optional ``reply_to`` object without discarding metadata."""
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    message_id = value.get("message_id")
    if message_id is not None and _nonempty_string(message_id) is None:
        return False
    part_index = value.get("part_index")
    if part_index is not None and (
        isinstance(part_index, bool)
        or not isinstance(part_index, int)
        or part_index < 0
    ):
        return False
    return True


def verify_signature(
    *,
    body: bytes,
    timestamp_header: str,
    signature_header: str,
    signing_secret: str,
    now: Optional[float] = None,
    drift: int = TIMESTAMP_DRIFT_SECONDS,
) -> bool:
    """Constant-time verify Linq's deprecated legacy webhook signature.

    Returns ``True`` iff the timestamp is within ``drift`` seconds of *now*
    AND ``signature_header == hex(hmac_sha256(secret, f"{ts}.{body}"))``.

    The signature header may optionally carry a ``sha256=`` prefix; both
    shapes are accepted.  Exposed at module scope so tests can exercise it
    without an adapter instance.
    """
    if not timestamp_header or not signature_header or not signing_secret:
        return False
    try:
        ts = int(timestamp_header)
    except (TypeError, ValueError):
        return False
    if abs((now if now is not None else time.time()) - ts) > drift:
        return False
    provided = signature_header[7:] if signature_header.startswith("sha256=") else signature_header
    message = f"{ts}.".encode("utf-8") + body
    expected = hmac.new(signing_secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    try:
        return hmac.compare_digest(expected, provided)
    except Exception:
        return False


def verify_standard_signature(
    *,
    body: bytes,
    webhook_id: str,
    timestamp_header: str,
    signature_header: str,
    signing_secret: str,
    now: Optional[float] = None,
    drift: int = TIMESTAMP_DRIFT_SECONDS,
) -> bool:
    """Verify a current Standard Webhooks signature from Linq.

    Linq signing secrets use ``whsec_<base64>``. The signed content is
    ``{webhook-id}.{webhook-timestamp}.{raw-body}``, and each space-separated
    signature candidate is formatted as ``v1,<base64-hmac>``.
    """
    if (
        not webhook_id
        or not timestamp_header
        or not signature_header
        or not signing_secret
    ):
        return False
    try:
        ts = int(timestamp_header)
    except (TypeError, ValueError):
        return False
    if abs((now if now is not None else time.time()) - ts) > drift:
        return False

    encoded_secret = (
        signing_secret[len("whsec_"):]
        if signing_secret.startswith("whsec_")
        else signing_secret
    )
    try:
        key = base64.b64decode(encoded_secret, validate=True)
    except (binascii.Error, ValueError):
        return False
    if not key:
        return False

    signed = f"{webhook_id}.{timestamp_header}.".encode("utf-8") + body
    expected = base64.b64encode(
        hmac.new(key, signed, hashlib.sha256).digest()
    ).decode("ascii")
    for candidate in signature_header.split():
        if not candidate.startswith("v1,"):
            continue
        if hmac.compare_digest(expected, candidate[3:]):
            return True
    return False


def verify_webhook_signature(
    *,
    body: bytes,
    signing_secret: str,
    webhook_id: str = "",
    standard_timestamp: str = "",
    standard_signature: str = "",
    legacy_timestamp: str = "",
    legacy_signature: str = "",
    now: Optional[float] = None,
    drift: int = TIMESTAMP_DRIFT_SECONDS,
) -> bool:
    """Verify either signature scheme Linq may include on a delivery.

    Linq sends the deprecated ``X-Webhook-*`` headers alongside Standard
    Webhooks headers for compatibility. Accepting either complete, valid
    signature lets existing subscriptions upgrade without rotating secrets;
    incomplete or invalid header sets never verify on their own.
    """
    standard_valid = all((webhook_id, standard_timestamp, standard_signature)) and (
        verify_standard_signature(
            body=body,
            webhook_id=webhook_id,
            timestamp_header=standard_timestamp,
            signature_header=standard_signature,
            signing_secret=signing_secret,
            now=now,
            drift=drift,
        )
    )
    legacy_valid = all((legacy_timestamp, legacy_signature)) and verify_signature(
        body=body,
        timestamp_header=legacy_timestamp,
        signature_header=legacy_signature,
        signing_secret=signing_secret,
        now=now,
        drift=drift,
    )
    return bool(standard_valid or legacy_valid)


def compile_mention_patterns(raw: Any) -> "list[re.Pattern]":
    """Compile group-mention wake words from config/env.

    ``raw`` may be a list (config or env JSON), a string (env var: a JSON
    list, or comma/newline-separated), or ``None`` (use Hermes defaults).
    Mirrors the Photon/BlueBubbles implementations so every iMessage channel
    accepts the same configuration shapes.
    """
    if raw is None:
        patterns: list = list(DEFAULT_MENTION_PATTERNS)
    elif isinstance(raw, str):
        text = raw.strip()
        try:
            loaded = json.loads(text) if text else []
        except Exception:
            loaded = None
        if isinstance(loaded, list):
            patterns = loaded
        else:
            patterns = [
                part.strip()
                for line in text.splitlines()
                for part in line.split(",")
            ]
    elif isinstance(raw, list):
        patterns = raw
    else:
        patterns = [raw]

    compiled: "list[re.Pattern]" = []
    for pattern in patterns:
        token = str(pattern).strip()
        if not token:
            continue
        try:
            compiled.append(re.compile(token, re.IGNORECASE))
        except re.error:
            # Skip invalid patterns rather than crashing the adapter; the
            # adapter logs these at warning level when it compiles them.
            continue
    return compiled


def message_matches_mention(text: str, patterns: "list[re.Pattern]") -> bool:
    if not text or not patterns:
        return False
    return any(p.search(text) for p in patterns)


def clean_mention_text(text: str, patterns: "list[re.Pattern]") -> str:
    """Strip a single leading wake word before dispatch.

    Custom mention patterns are regexes, so we only strip a *leading* match
    to avoid deleting ordinary words later in the prompt.
    """
    if not text:
        return text
    stripped = text.lstrip()
    for pattern in patterns:
        match = pattern.match(stripped)
        if match:
            cleaned = stripped[match.end():].lstrip(" ,:-")
            return cleaned or text
    return text


def extract_text(parts: list) -> str:
    """Join the ``value`` of every ``{"type": "text"}`` part."""
    out = []
    for part in parts or []:
        if isinstance(part, dict) and part.get("type") == "text":
            value = part.get("value")
            if value:
                out.append(str(value))
    return "\n".join(out)


def extract_media(parts: list) -> "list[dict]":
    """Return ``[{"url": ..., "mime_type": ...}]`` for every media part with a URL."""
    out = []
    for part in parts or []:
        if (
            isinstance(part, dict)
            and part.get("type") == "media"
            and part.get("url")
        ):
            out.append(
                {
                    "url": str(part["url"]),
                    "mime_type": str(part.get("mime_type") or ""),
                    "filename": part.get("filename"),
                }
            )
    return out


def normalize_message_received_data(
    raw: object,
    *,
    envelope_created_at: object = None,
) -> "Optional[dict]":
    """Normalize legacy and current Linq ``message.received`` payloads.

    Early Linq webhook payloads nested message fields under ``data.message``.
    Current deliveries use the API message resource directly, with ``id`` and
    ``parts`` on ``data`` plus nested ``chat`` and ``sender_handle`` records.
    Return the legacy-shaped contract consumed by the Hermes adapter so both
    payload generations follow the same dispatch path.
    """
    if not isinstance(raw, dict):
        return None

    legacy_message = raw.get("message")
    if isinstance(legacy_message, dict):
        if (
            _nonempty_string(raw.get("chat_id")) is None
            or _nonempty_string(raw.get("from")) is None
            or _nonempty_string(legacy_message.get("id")) is None
            or not isinstance(legacy_message.get("parts"), list)
            or not _valid_reply_to(legacy_message.get("reply_to"))
        ):
            return None
        return raw

    chat = raw.get("chat")
    sender = raw.get("sender_handle")
    if not isinstance(chat, dict) or not isinstance(sender, dict):
        return None
    chat_id = _nonempty_string(chat.get("id"))
    sender_handle = _nonempty_string(sender.get("handle"))
    message_id = _nonempty_string(raw.get("id"))
    if chat_id is None or sender_handle is None or message_id is None:
        return None
    if not isinstance(raw.get("parts"), list):
        return None
    if raw.get("direction") not in {"inbound", "outbound"}:
        return None
    reply_to = raw.get("reply_to")
    if not _valid_reply_to(reply_to):
        return None

    owner = chat.get("owner_handle")
    recipient_phone = (
        _nonempty_string(owner.get("handle")) if isinstance(owner, dict) else None
    )
    received_at = None
    for candidate in (raw.get("sent_at"), raw.get("created_at"), envelope_created_at):
        received_at = normalize_iso8601_timestamp(candidate)
        if received_at is not None:
            break
    if received_at is None:
        received_at = ""

    raw_reconciled_at = raw.get("reconciled_at")
    reconciled_at = normalize_iso8601_timestamp(raw_reconciled_at)
    if raw_reconciled_at is not None and reconciled_at is None:
        return None

    service = raw.get("service")
    if service not in {"iMessage", "SMS", "RCS"}:
        service = "iMessage"
    return {
        "chat_id": chat_id,
        "from": sender_handle,
        "recipient_phone": recipient_phone,
        "received_at": received_at,
        "is_from_me": raw.get("direction") == "outbound" or sender.get("is_me") is True,
        "is_group": chat.get("is_group") is True,
        "reconciled_at": reconciled_at,
        "service": service,
        "message": {
            "id": message_id,
            "parts": raw["parts"],
            "reply_to": reply_to,
        },
    }


def is_reconciled_message(data: dict) -> bool:
    """Return whether Linq marked this message as recovered historical data."""
    return normalize_iso8601_timestamp(data.get("reconciled_at")) is not None


def is_group_chat(data: dict) -> bool:
    """Classify an inbound Linq message as group vs. direct.

    Current Linq ``message.received`` payloads carry a first-class
    ``chat.is_group`` flag, which ``normalize_message_received_data`` maps to
    ``is_group`` on the normalized contract.  Legacy payloads lack a chat-type
    discriminator, so for those we fall back to the fields a group delivery is
    known to add: an ``is_group`` flag, a ``group_id``/``group_name``, or a
    ``participants`` list with more than two members.  Everything else is
    treated as a DM.
    """
    if coerce_bool(data.get("is_group")):
        return True
    if data.get("group_id") or data.get("group_name"):
        return True
    participants = data.get("participants")
    if isinstance(participants, list) and len(participants) > 2:
        return True
    chat_type = str(data.get("chat_type") or "").lower()
    return chat_type in {"group", "groupchat", "group_chat"}
