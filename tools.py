"""Hermes tools for conversation-native LINQ/iMessage features.

Every handler resolves the active LINQ chat from Hermes' task-local session
context.  Chat ids, phone numbers, and credentials are deliberately absent
from the model-facing schemas.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from functools import lru_cache
from typing import Any, Dict, Optional, Tuple

from . import auth as linq_auth
from .games import (
    GameError,
    GameState,
    decode_tic_tac_toe_url,
    encode_tic_tac_toe_url,
    optimal_o_move,
    tic_tac_toe_fallback_text,
    tic_tac_toe_layout,
)
from .linq_api import DEFAULT_API_BASE, HTTPX_AVAILABLE, LinqClient
from .experiences import (
    ExperienceError,
    ExperienceStore,
    KINDS,
    experience_secret,
    experience_settings,
    initial_state,
)


_SCREEN_EFFECTS = {
    "confetti",
    "fireworks",
    "lasers",
    "sparkles",
    "celebration",
    "hearts",
    "love",
    "balloons",
    "happy_birthday",
    "echo",
    "spotlight",
}
_BUBBLE_EFFECTS = {"slam", "loud", "gentle", "invisible"}
_TEXT_STYLES = {"bold", "italic", "strikethrough", "underline"}
_TEXT_ANIMATIONS = {
    "big",
    "small",
    "shake",
    "nod",
    "explode",
    "ripple",
    "bloom",
    "jitter",
}
_APP_LAYOUT_FIELDS = {
    "caption",
    "subcaption",
    "trailing_caption",
    "trailing_subcaption",
    "image_url",
    "image_title",
    "image_subtitle",
}
_SENSITIVE_RESPONSE_KEYS = {
    "from",
    "from_handle",
    "handle",
    "owner_handle",
    "phone_number",
    "recipient_phone",
    "sender_handle",
    "to",
    "participant",
    "participant_handle",
    "voter",
    "voter_handle",
}
_PHONE_PATTERN = re.compile(r"(?<!\w)\+?\d[\d\s().-]{7,}\d(?!\w)")


def _extra_config() -> Dict[str, Any]:
    try:
        from hermes_cli.config import load_config

        config = load_config() or {}
        return dict((((config.get("platforms") or {}).get("linq") or {}).get("extra") or {}))
    except Exception:
        return {}


def _client_config() -> Tuple[str, str]:
    extra = _extra_config()
    token = (
        os.getenv(linq_auth.ENV_TOKEN)
        or extra.get("api_token")
        or linq_auth.load_token()
        or ""
    )
    if not token:
        raise RuntimeError("LINQ is not authenticated; run `hermes linq setup`")
    api_base = os.getenv("LINQ_API_BASE") or extra.get("api_base") or DEFAULT_API_BASE
    return str(token), str(api_base)


def _tool_available() -> bool:
    if not HTTPX_AVAILABLE:
        return False
    try:
        _client_config()
        return True
    except Exception:
        return False


def _configured_app() -> Optional[Dict[str, Any]]:
    extra = _extra_config()
    name = os.getenv("LINQ_IMESSAGE_APP_NAME") or extra.get("imessage_app_name")
    team_id = os.getenv("LINQ_IMESSAGE_APP_TEAM_ID") or extra.get("imessage_app_team_id")
    bundle_id = os.getenv("LINQ_IMESSAGE_APP_BUNDLE_ID") or extra.get("imessage_app_bundle_id")
    if not name or not team_id or not bundle_id:
        return None
    if not re.fullmatch(r"[A-Z0-9]{10}", str(team_id)):
        return None
    app: Dict[str, Any] = {
        "name": str(name),
        "team_id": str(team_id),
        "bundle_id": str(bundle_id),
    }
    app_store_id = (
        os.getenv("LINQ_IMESSAGE_APP_STORE_ID") or extra.get("imessage_app_store_id")
    )
    if app_store_id not in (None, ""):
        try:
            app["app_store_id"] = int(app_store_id)
        except (TypeError, ValueError):
            return None
    return app


def _app_card_available() -> bool:
    return _tool_available() and _configured_app() is not None


@lru_cache(maxsize=8)
def _experience_store_for(path: str, call_url: str) -> ExperienceStore:
    """Reuse immutable store configuration; each operation still opens its own DB transaction."""
    return ExperienceStore(path, secret=experience_secret(path), call_url=call_url)


def _experience_store() -> ExperienceStore:
    """Resolve the restart-stable local store without exposing its ownership key."""
    path, call_url = experience_settings(_extra_config())
    return _experience_store_for(path, call_url)


def _experience_identifier(args: Dict[str, Any]) -> str:
    value = args.get("experience_id")
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise ValueError("experience_id must be an opaque identifier")
    return value


def _experience_url(identifier: str, revision: int) -> str:
    # This host is part of the signed Messages extension protocol. Keeping it
    # fixed prevents a server-side configuration drift from generating cards
    # the native client must (correctly) reject.
    return f"https://linq.symbaiex.com/linq/apps/experience/{identifier}?v=1&r={revision}"


def _experience_layout(session: Dict[str, Any]) -> Dict[str, str]:
    return {"caption": str(session.get("title") or session["kind"].replace("_", " ").title()), "subcaption": str(session.get("status") or session.get("summary") or "Ready")}


def _session(*, require_message: bool = False) -> Dict[str, str]:
    from gateway.session_context import get_session_env

    platform = get_session_env("HERMES_SESSION_PLATFORM", "").strip().lower()
    if platform != "linq":
        raise RuntimeError("This tool is available only inside an active LINQ iMessage turn")
    chat_id = get_session_env("HERMES_SESSION_CHAT_ID", "").strip()
    if not chat_id:
        raise RuntimeError("The current LINQ turn has no chat id")
    message_id = get_session_env("HERMES_SESSION_MESSAGE_ID", "").strip()
    if require_message and not message_id:
        raise RuntimeError("The current LINQ turn has no message to target")
    return {
        "chat_id": chat_id,
        "message_id": message_id,
        "user_id": get_session_env("HERMES_SESSION_USER_ID", "").strip(),
    }


def _json_result(value: Dict[str, Any]) -> str:
    return json.dumps(_sanitize_response(value), ensure_ascii=False, separators=(",", ":"))


def _sanitize_response(value: Any, *, key: str = "") -> Any:
    """Keep tool receipts useful without echoing participant identifiers."""
    if key in _SENSITIVE_RESPONSE_KEYS:
        return "<redacted>"
    if isinstance(value, dict):
        return {str(k): _sanitize_response(v, key=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_response(item) for item in value]
    if isinstance(value, str):
        return _PHONE_PATTERN.sub("<redacted-phone>", value)
    return value


def _whole_text_decoration(
    text: str, style: Optional[str], animation: Optional[str]
) -> Optional[list]:
    if style and animation:
        raise ValueError("Choose either text_style or text_animation, not both")
    if style and style not in _TEXT_STYLES:
        raise ValueError(f"Unsupported text style: {style}")
    if animation and animation not in _TEXT_ANIMATIONS:
        raise ValueError(f"Unsupported text animation: {animation}")
    if not style and not animation:
        return None
    if not text:
        raise ValueError("Text styles and animations require message text")
    end = len(text.encode("utf-16-le")) // 2
    decoration: Dict[str, Any] = {"range": [0, end]}
    decoration["style" if style else "animation"] = style or animation
    return [decoration]


def _effect(name: Optional[str]) -> Optional[Dict[str, str]]:
    if not name:
        return None
    if name in _SCREEN_EFFECTS:
        return {"type": "screen", "name": name}
    if name in _BUBBLE_EFFECTS:
        return {"type": "bubble", "name": name}
    raise ValueError(f"Unsupported iMessage effect: {name}")


def _poll_idempotency(trigger_id: str, question: str, options: list) -> str:
    material = json.dumps([trigger_id, question, options], ensure_ascii=False).encode("utf-8")
    return "hermes-poll-" + hashlib.sha256(material).hexdigest()[:32]


def _layout(args: Dict[str, Any]) -> Dict[str, Any]:
    supplied = args.get("layout") or {}
    if not isinstance(supplied, dict):
        raise ValueError("layout must be an object")
    layout = {k: v for k, v in supplied.items() if k in _APP_LAYOUT_FIELDS and v not in (None, "")}
    if not layout:
        raise ValueError("layout needs a caption or image field")
    if (layout.get("image_title") or layout.get("image_subtitle")) and not layout.get("image_url"):
        raise ValueError("image_title and image_subtitle require image_url")
    return layout


async def _handle_list_capabilities(args: Dict[str, Any], **_: Any) -> str:
    """Return a truthful, non-sensitive inventory for the active LINQ turn."""
    del args
    _session()
    app_configured = _configured_app() is not None
    _, call_url = experience_settings(_extra_config())
    call_configured = (
        initial_state("call", call_url=call_url).get("availability") == "ready"
    )
    return _json_result(
        {
            "success": True,
            "transport": "linq_imessage",
            "messageFeatures": {
                "editableProgress": True,
                "nativePolls": True,
                "tapbacksAndUnicodeReactions": True,
                "screenAndBubbleEffects": True,
                "animatedAndStyledText": True,
                "richLinks": True,
                "voiceMemos": True,
                "consentedLocation": True,
            },
            "messagesExtension": {
                "configured": app_configured,
                "ticTacToe": app_configured,
                "partyCards": app_configured,
            },
            "hermesParty": {
                "stateService": True,
                "kinds": sorted(KINDS),
                "createThenSend": [
                    "linq_start_experience",
                    "linq_send_experience_card",
                ],
            },
            "callHandoff": {
                "configured": call_configured,
                "requiresOneTimeApproval": True,
            },
            "unsupportedDirectApiFeatures": [
                "genmoji_asset_send",
                "sticker_reaction_send",
            ],
        }
    )


async def _handle_rich_message(args: Dict[str, Any], **_: Any) -> str:
    session = _session()
    text = str(args.get("text") or "")
    link_url = str(args.get("link_url") or "") or None
    if not text and not link_url:
        raise ValueError("Provide text or link_url")
    decorations = _whole_text_decoration(
        text, args.get("text_style"), args.get("text_animation")
    )
    token, api_base = _client_config()
    async with LinqClient(token, api_base=api_base) as client:
        results = []
        if text:
            results.append(
                await client.send_message(
                    session["chat_id"],
                    text=text,
                    effect=_effect(args.get("effect")),
                    text_decorations=decorations,
                    preferred_service="iMessage",
                )
            )
        if link_url:
            results.append(
                await client.send_message(
                    session["chat_id"],
                    link_url=link_url,
                    effect=_effect(args.get("effect")) if not text else None,
                    preferred_service="iMessage",
                )
            )
    return _json_result({"success": True, "messages": results})


async def _handle_reaction(args: Dict[str, Any], **_: Any) -> str:
    session = _session(require_message=True)
    message_id = str(args.get("message_id") or session["message_id"])
    reaction_type = str(args.get("reaction_type") or "like")
    custom_emoji = str(args.get("custom_emoji") or "") or None
    token, api_base = _client_config()
    async with LinqClient(token, api_base=api_base) as client:
        success = await client.send_reaction(
            message_id,
            reaction_type,
            operation=str(args.get("operation") or "add"),
            custom_emoji=custom_emoji,
            part_index=int(args.get("part_index", 0)),
        )
    return _json_result({"success": success, "message_id": message_id})


async def _handle_create_poll(args: Dict[str, Any], **_: Any) -> str:
    session = _session()
    question = str(args.get("question") or "").strip()
    options = [str(item).strip() for item in (args.get("options") or [])]
    if not question:
        raise ValueError("question is required")
    if len(options) < 2 or any(not option for option in options):
        raise ValueError("At least two non-empty options are required")
    idempotency = _poll_idempotency(session["message_id"], question, options)
    token, api_base = _client_config()
    async with LinqClient(token, api_base=api_base) as client:
        question_result = await client.send_message(
            session["chat_id"],
            text=question,
            preferred_service="iMessage",
            idempotency_key=f"{idempotency}-question",
        )
        poll = await client.create_poll(
            session["chat_id"], options, idempotency_key=idempotency
        )
    return _json_result({"success": True, "question_message": question_result, "poll": poll})


async def _handle_get_poll(args: Dict[str, Any], **_: Any) -> str:
    _session()
    message_id = str(args.get("message_id") or "").strip()
    if not message_id:
        raise ValueError("message_id is required")
    token, api_base = _client_config()
    async with LinqClient(token, api_base=api_base) as client:
        poll = await client.get_poll(message_id)
    return _json_result({"success": True, "poll": poll})


async def _handle_add_poll_options(args: Dict[str, Any], **_: Any) -> str:
    _session()
    message_id = str(args.get("message_id") or "").strip()
    options = [str(item).strip() for item in (args.get("options") or [])]
    if not message_id:
        raise ValueError("message_id is required")
    token, api_base = _client_config()
    async with LinqClient(token, api_base=api_base) as client:
        poll = await client.add_poll_options(message_id, options)
    return _json_result({"success": True, "poll": poll})


async def _handle_vote_poll(args: Dict[str, Any], **_: Any) -> str:
    _session()
    message_id = str(args.get("message_id") or "").strip()
    option_id = str(args.get("option_id") or "").strip()
    if not message_id or not option_id:
        raise ValueError("message_id and option_id are required")
    token, api_base = _client_config()
    async with LinqClient(token, api_base=api_base) as client:
        poll = await client.vote_poll(
            message_id, option_id, operation=str(args.get("operation") or "add")
        )
    return _json_result({"success": True, "poll": poll})


async def _handle_check_imessage(args: Dict[str, Any], **_: Any) -> str:
    session = _session()
    if not session["user_id"]:
        raise RuntimeError("The current LINQ turn has no participant address")
    token, api_base = _client_config()
    async with LinqClient(token, api_base=api_base) as client:
        result = await client.check_imessage_capability(session["user_id"])
    capability = {
        key: result[key]
        for key in ("available", "service")
        if key in result
    }
    return _json_result({"success": True, "capability": capability})


async def _handle_request_location(args: Dict[str, Any], **_: Any) -> str:
    session = _session()
    token, api_base = _client_config()
    async with LinqClient(token, api_base=api_base) as client:
        result = await client.request_location(session["chat_id"])
    return _json_result({"success": True, "request": result})


async def _handle_get_location(args: Dict[str, Any], **_: Any) -> str:
    session = _session()
    token, api_base = _client_config()
    async with LinqClient(token, api_base=api_base) as client:
        result = await client.get_location(session["chat_id"])
    return _json_result({"success": True, "location": result})


async def _handle_voice_memo(args: Dict[str, Any], **_: Any) -> str:
    session = _session()
    audio_url = str(args.get("audio_url") or "").strip()
    if not audio_url.lower().startswith("https://"):
        raise ValueError("audio_url must be a public HTTPS URL")
    token, api_base = _client_config()
    async with LinqClient(token, api_base=api_base) as client:
        result = await client.send_voice_memo(
            session["chat_id"], voice_memo_url=audio_url
        )
    return _json_result({"success": True, "voice_memo": result})


async def _handle_send_app_card(args: Dict[str, Any], **_: Any) -> str:
    session = _session()
    app = _configured_app()
    if app is None:
        raise RuntimeError("No verified Messages extension identity is configured")
    token, api_base = _client_config()
    async with LinqClient(token, api_base=api_base) as client:
        result = await client.send_imessage_app_card(
            session["chat_id"],
            app=app,
            layout=_layout(args),
            url=str(args.get("url") or "") or None,
            fallback_text=str(args.get("fallback_text") or "") or None,
            interactive=bool(args.get("interactive", True)),
        )
    return _json_result({"success": True, **result})


async def _handle_update_app_card(args: Dict[str, Any], **_: Any) -> str:
    _session()
    message_id = str(args.get("message_id") or "").strip()
    if not message_id:
        raise ValueError("message_id is required")
    token, api_base = _client_config()
    async with LinqClient(token, api_base=api_base) as client:
        result = await client.update_imessage_app_card(
            message_id,
            layout=_layout(args),
            url=str(args.get("url") or "") or None,
            fallback_text=str(args.get("fallback_text") or "") or None,
            interactive=bool(args.get("interactive", True)),
        )
    return _json_result({"success": True, "card": result})


async def _send_tic_tac_toe_card(state: GameState) -> str:
    session = _session()
    app = _configured_app()
    if app is None:
        raise RuntimeError("No verified Messages extension identity is configured")
    token, api_base = _client_config()
    async with LinqClient(token, api_base=api_base) as client:
        result = await client.send_imessage_app_card(
            session["chat_id"],
            app=app,
            layout=tic_tac_toe_layout(state),
            url=encode_tic_tac_toe_url(state),
            # This stays a concise compatibility label, rather than a second
            # ordinary-message reply that could downgrade the app experience.
            fallback_text=tic_tac_toe_fallback_text(state),
            interactive=True,
        )
    return _json_result({"success": True, "state_url": encode_tic_tac_toe_url(state), **result})


async def _handle_start_tic_tac_toe(args: Dict[str, Any], **_: Any) -> str:
    del args
    return await _send_tic_tac_toe_card(GameState.empty())


async def _handle_play_tic_tac_toe(args: Dict[str, Any], **_: Any) -> str:
    value = str(args.get("state_url") or "").strip()
    if not value:
        raise ValueError("state_url is required")
    state = decode_tic_tac_toe_url(value)
    if state.is_finished or state.turn != "o":
        raise GameError("state_url must be an unfinished O turn")
    return await _send_tic_tac_toe_card(state.play(optimal_o_move(state)))


async def _handle_start_experience(args: Dict[str, Any], **_: Any) -> str:
    session = _session()
    kind = str(args.get("kind") or "")
    data = args.get("data") or {}
    if not isinstance(data, dict):
        raise ValueError("data must be an object")
    card = _experience_store().create(session["chat_id"], kind, data)
    return _json_result({"success": True, "experience": card, "url": _experience_url(card["id"], card["revision"])})


async def _handle_read_experience(args: Dict[str, Any], **_: Any) -> str:
    session = _session()
    card = _experience_store().read(_experience_identifier(args), session["chat_id"])
    return _json_result({"success": True, "experience": card, "url": _experience_url(card["id"], card["revision"])})


async def _handle_advance_experience(args: Dict[str, Any], **_: Any) -> str:
    session = _session(require_message=True)
    identifier = _experience_identifier(args)
    revision = args.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
        raise ValueError("revision must be a nonnegative integer")
    action = args.get("action")
    if not isinstance(action, dict):
        raise ValueError("action must be an object")
    command_id = args.get("command_id")
    if command_id in (None, ""):
        command_id = session["message_id"]
    if not isinstance(command_id, str) or len(command_id) > 128:
        raise ValueError("command_id must be bounded text")
    card = _experience_store().advance(identifier, session["chat_id"], action, revision=revision, command_id=command_id)
    return _json_result({"success": True, "experience": card, "url": _experience_url(card["id"], card["revision"])})


async def _send_experience_card(args: Dict[str, Any], *, update: bool) -> str:
    session = _session(require_message=update)
    app = _configured_app()
    if app is None:
        raise RuntimeError("No verified Messages extension identity is configured")
    card = _experience_store().read(_experience_identifier(args), session["chat_id"])
    token, api_base = _client_config()
    card_url = _experience_url(card["id"], card["revision"])
    kwargs = {"layout": _experience_layout(card), "url": card_url, "fallback_text": f"{card['kind'].replace('_', ' ').title()} card", "interactive": True}
    async with LinqClient(token, api_base=api_base) as client:
        if update:
            result = await client.update_imessage_app_card(session["message_id"], **kwargs)
        else:
            result = await client.send_imessage_app_card(session["chat_id"], app=app, **kwargs)
    return _json_result({"success": True, "experience": card, "url": card_url, "card": result})


async def _handle_send_experience_card(args: Dict[str, Any], **_: Any) -> str:
    return await _send_experience_card(args, update=False)


async def _handle_update_experience_card(args: Dict[str, Any], **_: Any) -> str:
    return await _send_experience_card(args, update=True)


_RICH_SCHEMA = {
    "description": "Send a deliberately rich iMessage in the current conversation. Use only when an effect, animated/styled text, or native rich-link preview adds value; ordinary replies should stay ordinary.",
    "parameters": {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "Message text."},
            "link_url": {"type": "string", "description": "Optional HTTPS URL rendered as a native rich preview."},
            "effect": {"type": "string", "enum": sorted(_SCREEN_EFFECTS | _BUBBLE_EFFECTS)},
            "text_style": {"type": "string", "enum": sorted(_TEXT_STYLES)},
            "text_animation": {"type": "string", "enum": sorted(_TEXT_ANIMATIONS)},
        },
        "additionalProperties": False,
    },
}

_REACTION_SCHEMA = {
    "description": "Add or remove a native iMessage tapback or Unicode emoji reaction. Defaults to the message that triggered this turn. This supports Unicode emoji, not outbound stickers or Genmoji assets.",
    "parameters": {
        "type": "object",
        "properties": {
            "message_id": {"type": "string", "description": "Optional prior LINQ message id; omit for the current inbound message."},
            "reaction_type": {"type": "string", "enum": ["love", "like", "dislike", "laugh", "emphasize", "question", "custom"]},
            "custom_emoji": {"type": "string", "description": "Required when reaction_type is custom."},
            "operation": {"type": "string", "enum": ["add", "remove"], "default": "add"},
            "part_index": {"type": "integer", "minimum": 0, "default": 0},
        },
        "additionalProperties": False,
    },
}

_CREATE_POLL_SCHEMA = {
    "description": "Start a native iMessage poll in the current chat. Ideal for trivia, branching stories, turn choices, votes, and lightweight games. The tool sends the question as text because Apple's poll bubble has options but no title.",
    "parameters": {
        "type": "object",
        "properties": {
            "question": {"type": "string"},
            "options": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 12},
        },
        "required": ["question", "options"],
        "additionalProperties": False,
    },
}

_POLL_ID_SCHEMA = {
    "description": "Read the current options, voters, and tally for a native iMessage poll.",
    "parameters": {
        "type": "object",
        "properties": {"message_id": {"type": "string", "description": "Poll-definition message id returned when the poll was created."}},
        "required": ["message_id"],
        "additionalProperties": False,
    },
}

_ADD_POLL_OPTIONS_SCHEMA = {
    "description": "Append new immutable options to an existing native iMessage poll.",
    "parameters": {
        "type": "object",
        "properties": {
            "message_id": {"type": "string"},
            "options": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        },
        "required": ["message_id", "options"],
        "additionalProperties": False,
    },
}

_VOTE_POLL_SCHEMA = {
    "description": "Cast or remove the agent line's vote on one option in a native iMessage poll. Use this when the agent is a participant in a game or decision.",
    "parameters": {
        "type": "object",
        "properties": {
            "message_id": {"type": "string"},
            "option_id": {"type": "string"},
            "operation": {"type": "string", "enum": ["add", "remove"], "default": "add"},
        },
        "required": ["message_id", "option_id"],
        "additionalProperties": False,
    },
}

_NO_ARGS_SCHEMA = {"parameters": {"type": "object", "properties": {}, "additionalProperties": False}}

_LIST_CAPABILITIES_SCHEMA = {
    **_NO_ARGS_SCHEMA,
    "description": "Inspect the LINQ/iMessage and Hermes Party capabilities actually configured for this agent. Use before answering what was upgraded, what custom features exist, or whether a Party experience is available; never deny those capabilities from memory alone.",
}

_VOICE_SCHEMA = {
    "description": "Send a public HTTPS audio file as a native iMessage voice-memo bubble. Local generated speech is delivered automatically through the platform's native voice hook instead.",
    "parameters": {
        "type": "object",
        "properties": {"audio_url": {"type": "string"}},
        "required": ["audio_url"],
        "additionalProperties": False,
    },
}

_APP_LAYOUT_SCHEMA = {
    "type": "object",
    "properties": {field: {"type": "string"} for field in sorted(_APP_LAYOUT_FIELDS)},
    "additionalProperties": False,
}

_SEND_APP_SCHEMA = {
    "description": "Send an iMessage app card backed by the operator's configured, real Messages extension. Hidden unless verified app identity is configured; never invent app identifiers.",
    "parameters": {
        "type": "object",
        "properties": {
            "url": {"type": "string"},
            "fallback_text": {"type": "string"},
            "interactive": {"type": "boolean", "default": True},
            "layout": _APP_LAYOUT_SCHEMA,
        },
        "required": ["layout"],
        "additionalProperties": False,
    },
}

_UPDATE_APP_SCHEMA = {
    "description": "Redraw a delivered iMessage app card in place. Always continue with the new message id returned by each update.",
    "parameters": {
        "type": "object",
        "properties": {
            "message_id": {"type": "string"},
            "url": {"type": "string"},
            "fallback_text": {"type": "string"},
            "interactive": {"type": "boolean", "default": True},
            "layout": _APP_LAYOUT_SCHEMA,
        },
        "required": ["message_id", "layout"],
        "additionalProperties": False,
    },
}

_START_TIC_TAC_TOE_SCHEMA = {
    "description": "Start a first-class Tic-Tac-Toe card in the current LINQ iMessage chat. The human is X and Hermes is O. Use only after the user asks to play.",
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
}

_PLAY_TIC_TAC_TOE_SCHEMA = {
    "description": "Play Hermes' optimal O move from an inbound LINQ Tic-Tac-Toe state URL, then send the next interactive card. Use only for the exact tic-tac-toe URL received from the user.",
    "parameters": {
        "type": "object",
        "properties": {"state_url": {"type": "string", "description": "Exact inbound https://linq.symbaiex.com/linq/apps/tic-tac-toe state URL."}},
        "required": ["state_url"],
        "additionalProperties": False,
    },
}

_EXPERIENCE_ID_SCHEMA = {"type": "object", "properties": {"experience_id": {"type": "string"}}, "required": ["experience_id"], "additionalProperties": False}
_START_EXPERIENCE_SCHEMA = {
    "description": "Start a durable, chat-scoped Hermes Party experience. Use for connect four, trivia, dungeon GM, mission approval, collaborative creation, pet progression, location quests without coordinates, task dashboards, collectibles, commerce approval carts, or configured call handoffs. Commerce never charges or refunds.",
    "parameters": {"type": "object", "properties": {"kind": {"type": "string", "enum": sorted(KINDS)}, "data": {"type": "object"}}, "required": ["kind"], "additionalProperties": False},
}
_READ_EXPERIENCE_SCHEMA = {"description": "Read a durable experience owned by the current LINQ chat.", "parameters": _EXPERIENCE_ID_SCHEMA}
_ADVANCE_EXPERIENCE_SCHEMA = {
    "description": "Advance a chat-scoped experience with optimistic revision control. Reuse command_id when retrying the same action.",
    "parameters": {"type": "object", "properties": {"experience_id": {"type": "string"}, "revision": {"type": "integer", "minimum": 0}, "command_id": {"type": "string"}, "action": {"type": "object"}}, "required": ["experience_id", "revision", "action"], "additionalProperties": False},
}
_SEND_EXPERIENCE_SCHEMA = {"description": "Send an identity-gated iMessage card for an existing experience in this chat.", "parameters": _EXPERIENCE_ID_SCHEMA}
_UPDATE_EXPERIENCE_SCHEMA = {"description": "Redraw the experience card that triggered this turn. The current inbound message is always the update target.", "parameters": _EXPERIENCE_ID_SCHEMA}


def register_tools(ctx: Any) -> None:
    """Register LINQ tools with Hermes' global tool registry."""
    tools = (
        ("linq_list_capabilities", _LIST_CAPABILITIES_SCHEMA, _handle_list_capabilities, _tool_available, "🧭"),
        ("linq_send_rich_message", _RICH_SCHEMA, _handle_rich_message, _tool_available, "✨"),
        ("linq_react", _REACTION_SCHEMA, _handle_reaction, _tool_available, "💬"),
        ("linq_create_poll", _CREATE_POLL_SCHEMA, _handle_create_poll, _tool_available, "🎮"),
        ("linq_get_poll", _POLL_ID_SCHEMA, _handle_get_poll, _tool_available, "📊"),
        ("linq_add_poll_options", _ADD_POLL_OPTIONS_SCHEMA, _handle_add_poll_options, _tool_available, "➕"),
        ("linq_vote_poll", _VOTE_POLL_SCHEMA, _handle_vote_poll, _tool_available, "🗳️"),
        ("linq_check_imessage", {**_NO_ARGS_SCHEMA, "description": "Check whether the current participant is reachable through iMessage before using iMessage-only features."}, _handle_check_imessage, _tool_available, "🔵"),
        ("linq_request_location", {**_NO_ARGS_SCHEMA, "description": "Send Apple's consent prompt asking the current 1:1 iMessage participant to share location. Use only when the user requested or clearly expects it."}, _handle_request_location, _tool_available, "📍"),
        ("linq_get_location", {**_NO_ARGS_SCHEMA, "description": "Read current consented location data for participants in this LINQ chat."}, _handle_get_location, _tool_available, "🗺️"),
        ("linq_send_voice_memo", _VOICE_SCHEMA, _handle_voice_memo, _tool_available, "🎙️"),
        ("linq_send_app_card", _SEND_APP_SCHEMA, _handle_send_app_card, _app_card_available, "🃏"),
        ("linq_update_app_card", _UPDATE_APP_SCHEMA, _handle_update_app_card, _tool_available, "🔄"),
        ("linq_start_tic_tac_toe", _START_TIC_TAC_TOE_SCHEMA, _handle_start_tic_tac_toe, _app_card_available, "⭕"),
        ("linq_play_tic_tac_toe", _PLAY_TIC_TAC_TOE_SCHEMA, _handle_play_tic_tac_toe, _app_card_available, "⭕"),
        ("linq_start_experience", _START_EXPERIENCE_SCHEMA, _handle_start_experience, _tool_available, "🎲"),
        ("linq_read_experience", _READ_EXPERIENCE_SCHEMA, _handle_read_experience, _tool_available, "📖"),
        ("linq_advance_experience", _ADVANCE_EXPERIENCE_SCHEMA, _handle_advance_experience, _tool_available, "🎯"),
        ("linq_send_experience_card", _SEND_EXPERIENCE_SCHEMA, _handle_send_experience_card, _app_card_available, "🃏"),
        ("linq_update_experience_card", _UPDATE_EXPERIENCE_SCHEMA, _handle_update_experience_card, _app_card_available, "🔄"),
    )
    for name, schema, handler, check_fn, emoji in tools:
        ctx.register_tool(
            name=name,
            toolset="linq_imessage",
            schema=schema,
            handler=handler,
            check_fn=check_fn,
            is_async=True,
            emoji=emoji,
        )
