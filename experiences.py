"""Durable, privacy-safe state for Hermes Party experience cards.

The store deliberately keeps only an HMAC of the owning LINQ chat.  Public
cards are capability URLs (opaque ids), so neither a chat id nor participant
data is ever rendered into a card, URL, or tool receipt.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import math
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from html import escape
from pathlib import Path
from typing import Any, Dict, Iterator, Mapping, Optional
from urllib.parse import urlsplit
import re


MAX_JSON_BYTES = 32 * 1024
MAX_BODY_BYTES = 8 * 1024
KINDS = frozenset((
    "connect_four", "trivia", "dungeon", "mission", "creation", "pet",
    "profile", "location_quest", "dashboard", "collectible", "commerce", "call",
))
_SENSITIVE_KEYS = frozenset(("phone", "phone_number", "handle", "email", "email_address", "participant", "participants", "participant_id", "user_id", "sender", "address", "coordinates", "latitude", "longitude", "lat", "lng", "location", "payment", "payment_method", "card_number", "account_number", "routing_number", "token", "secret", "api_key", "password", "credential"))
_PHONE_PATTERN = re.compile(r"(?<!\w)\+?\d[\d\s().-]{7,}\d(?!\w)")
_EMAIL_PATTERN = re.compile(r"(?<![\w.+-])[\w.+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?!\w)")
_INPUT_KEYS = {
    "connect_four": {"title"},
    "trivia": {"title", "question", "options", "answer"},
    "dungeon": {"title", "scene"},
    "mission": {"title", "items"},
    "creation": {"title", "items", "prompt"},
    "pet": {"title", "name"},
    "profile": {"title", "xp", "level", "streak"},
    "location_quest": {"title", "quest"},
    "dashboard": {"title", "tasks"},
    "collectible": {"title", "stickers", "collectible_image_url"},
    "commerce": {"title", "cart"},
    "call": {"title"},
}


class ExperienceError(ValueError):
    """A safe, user-correctable card request error."""


class NotFound(ExperienceError):
    pass


class OwnershipDenied(ExperienceError):
    pass


class RevisionConflict(ExperienceError):
    pass


def experience_settings(extra: Optional[Mapping[str, Any]] = None) -> tuple[str, str]:
    """Resolve the shared database and call-handoff configuration."""
    extra = extra or {}
    path = str(
        extra.get("experience_db")
        or os.getenv("LINQ_EXPERIENCE_DB")
        or os.path.join(
            os.path.expanduser("~"), ".hermes", "linq-experiences.sqlite3"
        )
    )
    call_url = str(
        extra.get("call_handoff_url") or os.getenv("LINQ_CALL_HANDOFF_URL") or ""
    )
    return path, call_url


def _now() -> int:
    return int(time.time())


def _safe_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 5:
        raise ExperienceError("experience data is too deeply nested")
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ExperienceError("experience number is invalid")
        return value
    if isinstance(value, str):
        if len(value) > 512:
            raise ExperienceError("experience text is too long")
        if _PHONE_PATTERN.search(value) or _EMAIL_PATTERN.search(value):
            raise ExperienceError("experience data contains a restricted value")
        return value
    if isinstance(value, list):
        if len(value) > 50:
            raise ExperienceError("experience list is too large")
        return [_safe_value(item, depth=depth + 1) for item in value]
    if isinstance(value, dict):
        if len(value) > 50:
            raise ExperienceError("experience object is too large")
        result = {}
        for key, item in value.items():
            key = str(key)
            if len(key) > 64 or key.lower() in _SENSITIVE_KEYS:
                raise ExperienceError("experience data contains a restricted field")
            result[key] = _safe_value(item, depth=depth + 1)
        return result
    raise ExperienceError("experience data must be JSON values")


def _json(value: Any) -> str:
    value = _safe_value(value)
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_JSON_BYTES:
        raise ExperienceError("experience data is too large")
    return encoded


def _text(value: Any, default: str = "", *, maximum: int = 256) -> str:
    value = default if value is None else value
    if not isinstance(value, str):
        raise ExperienceError("experience text is invalid")
    result = value.strip()
    if len(result) > maximum:
        raise ExperienceError("experience text is too long")
    return _safe_value(result)


def _string_list(value: Any, *, maximum: int = 24) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > maximum:
        raise ExperienceError("experience list is invalid")
    if any(not isinstance(item, str) for item in value):
        raise ExperienceError("experience list text is invalid")
    return [_text(item) for item in value]


def _records(value: Any, *, allowed: set[str], maximum: int = 24) -> list[Dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > maximum:
        raise ExperienceError("experience records are invalid")
    result: list[Dict[str, Any]] = []
    for index, item in enumerate(value):
        if isinstance(item, str):
            item = {"id": f"item-{index}", "title": item}
        if not isinstance(item, dict) or set(item) - allowed:
            raise ExperienceError("experience record contains unsupported fields")
        record: Dict[str, Any] = {}
        for key, raw in item.items():
            if key in {"done"}:
                if not isinstance(raw, bool):
                    raise ExperienceError("experience record flag is invalid")
                record[key] = raw
            elif key in {"quantity"}:
                if not isinstance(raw, int) or raw < 1 or raw > 99:
                    raise ExperienceError("experience quantity is invalid")
                record[key] = raw
            elif key in {"unit_price"}:
                if (
                    not isinstance(raw, (int, float))
                    or isinstance(raw, bool)
                    or not math.isfinite(raw)
                    or raw < 0
                    or raw > 1_000_000
                ):
                    raise ExperienceError("experience price is invalid")
                record[key] = raw
            elif key == "currency":
                if not isinstance(raw, str) or not re.fullmatch(r"[A-Z]{3}", raw):
                    raise ExperienceError("experience currency is invalid")
                record[key] = raw
            else:
                record[key] = _text(raw, maximum=512 if key == "description" else 128)
        record.setdefault("id", f"item-{index}")
        record.setdefault("title", "Item")
        result.append(record)
    return result


def _public_https_url(value: Any, *, allowed_hosts: Optional[frozenset[str]] = None) -> Optional[str]:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError:
        return None
    hostname = (parsed.hostname or "").lower()
    unsafe_host = not hostname or hostname == "localhost" or hostname.endswith((".local", ".lan", ".home", ".internal"))
    try:
        address = ipaddress.ip_address(hostname)
        unsafe_host = unsafe_host or address.is_private or address.is_loopback or address.is_link_local or address.is_reserved or address.is_unspecified
    except ValueError:
        pass
    if (
        parsed.scheme.lower() != "https"
        or unsafe_host
        or parsed.username
        or parsed.password
        or port not in (None, 443)
        or (allowed_hosts is not None and hostname not in allowed_hosts)
    ):
        return None
    return value


def experience_secret(database_path: str) -> bytes:
    """Load or atomically create the stable ownership key beside the database."""
    database = Path(database_path)
    key_path = Path(f"{database_path}.key")
    key_path.parent.mkdir(parents=True, exist_ok=True)
    if not key_path.exists() and database.exists() and database.stat().st_size > 0:
        raise ExperienceError("experience ownership key is missing")
    try:
        descriptor = os.open(
            str(key_path),
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_BINARY", 0),
            0o600,
        )
    except FileExistsError:
        descriptor = None
    if descriptor is not None:
        try:
            remaining = memoryview(secrets.token_bytes(32))
            while remaining:
                written = os.write(descriptor, remaining)
                if written <= 0:
                    raise OSError("ownership key write did not progress")
                remaining = remaining[written:]
        finally:
            os.close(descriptor)
    try:
        os.chmod(key_path, 0o600)
        value = key_path.read_bytes()
    except OSError as exc:
        raise ExperienceError("experience ownership key is unavailable") from exc
    if len(value) != 32:
        raise ExperienceError("experience ownership key is invalid")
    return value


def _action(identifier: str, title: str, operation: str, metadata: Optional[Dict[str, Any]] = None, *, style: str = "normal") -> Dict[str, Any]:
    return {"id": identifier, "title": title, "style": style, "operation": operation, "metadata": metadata or {}}


def _actions(kind: str, state: Dict[str, Any]) -> list[Dict[str, Any]]:
    if kind == "connect_four" and state.get("status") == "playing":
        return [_action(f"drop-{column}", f"Drop in {column + 1}", "drop", {"column": column}) for column in range(7)]
    if kind == "trivia" and not state.get("answered"):
        return [_action(f"answer-{index}", str(option), "answer", {"choice": index}) for index, option in enumerate(state.get("options", []))]
    if kind == "dungeon":
        return [
            _action("explore", "Explore", "choose", {"choice": "Explore the next passage"}),
            _action("talk", "Talk", "choose", {"choice": "Talk to whoever is nearby"}),
            _action("camp", "Make camp", "choose", {"choice": "Make camp and regroup"}),
        ]
    if kind == "mission" and state.get("status") == "pending":
        return [_action("approve", "Approve", "approve", {"approved": True}, style="primary"), _action("decline", "Decline", "approve", {"approved": False}, style="destructive")]
    if kind == "creation":
        return [_action("add-spark", "Add a spark", "add", {"item": "A new shared idea"})]
    if kind == "pet":
        return [_action("care", "Care for pet", "care", {"mood": "happy"}, style="primary")]
    if kind == "profile":
        return [_action("earn-xp", "Log progress", "progress", {"amount": 1})]
    if kind == "location_quest":
        return [_action("progress", "Mark checkpoint", "progress", {"amount": 1})]
    if kind == "dashboard":
        return [_action(f"toggle-{task.get('id')}", str(task.get("title") or task.get("label") or "Task"), "toggle", {"id": str(task.get("id"))}) for task in state.get("tasks", []) if isinstance(task, dict) and task.get("id") is not None]
    if kind == "collectible":
        return [_action(f"select-{item.get('id')}", str(item.get("title") or item.get("name") or "Collectible"), "select", {"id": str(item.get("id"))}) for item in state.get("stickers", []) if isinstance(item, dict) and item.get("id") is not None]
    if kind == "commerce" and state.get("approval") == "pending":
        return [_action("approve-cart", "Approve cart", "approve", {"approved": True}, style="primary"), _action("decline-cart", "Decline", "approve", {"approved": False}, style="destructive")]
    if kind == "call" and state.get("availability") == "ready" and state.get("handoff") != "requested":
        return [_action("request-call", "Request handoff", "handoff", style="primary")]
    return []


def _summary(kind: str, state: Dict[str, Any]) -> str:
    if kind == "connect_four":
        return "Your turn" if state.get("status") == "playing" else str(state.get("status") or "Game complete")
    if kind == "trivia":
        return str(state.get("question") or "Choose an answer")
    if kind == "dungeon":
        return str(state.get("scene") or "Choose the party's next move")
    if kind == "mission":
        return f"{len(state.get('items', []))} mission item(s) awaiting review"
    if kind == "creation":
        return str(state.get("prompt") or "Create together")
    if kind == "pet":
        return f"{state.get('name', 'Party Pal')} · level {state.get('level', 1)}"
    if kind == "profile":
        return f"Level {state.get('level', 1)} · {state.get('xp', 0)} XP"
    if kind == "location_quest":
        return str(state.get("quest") or "Explore nearby")
    if kind == "dashboard":
        return f"{len(state.get('tasks', []))} task(s)"
    if kind == "collectible":
        return f"{len(state.get('stickers', []))} collectible(s)"
    if kind == "commerce":
        return f"{len(state.get('cart', []))} cart item(s); approval only"
    return "Open the validated handoff" if state.get("availability") == "ready" else str(state.get("reason") or "Unavailable")


def _connect_four_winner(board: list[str]) -> Optional[str]:
    for row in range(6):
        for column in range(7):
            token = board[row * 7 + column]
            if not token:
                continue
            for row_step, column_step in ((0, 1), (1, 0), (1, 1), (1, -1)):
                end_row, end_column = row + row_step * 3, column + column_step * 3
                if 0 <= end_row < 6 and 0 <= end_column < 7 and all(board[(row + row_step * offset) * 7 + column + column_step * offset] == token for offset in range(4)):
                    return token
    return None


def _connect_four_reply(board: list[str]) -> Optional[int]:
    legal = [column for column in range(7) if not board[column]]
    for token in ("A", "H"):
        for column in legal:
            candidate = list(board)
            row = next(row for row in range(5, -1, -1) if not candidate[row * 7 + column])
            candidate[row * 7 + column] = token
            if _connect_four_winner(candidate) == token:
                return column
    return next((column for column in (3, 2, 4, 1, 5, 0, 6) if column in legal), None)


def _public(session: Dict[str, Any]) -> Dict[str, Any]:
    state = json.loads(json.dumps(session["state"]))
    # The answer remains in the private SQLite state only until an answer is
    # submitted; otherwise the public fallback would spoil the trivia card.
    if session["kind"] == "trivia" and not state.get("answered"):
        state.pop("answer", None)
    if session["kind"] == "call" and state.get("handoff") != "requested":
        state.pop("call_url", None)
    title = str(state.pop("title", None) or session["kind"].replace("_", " ").title())
    status = state.get("status") or state.get("phase") or state.get("availability") or state.get("mood") or state.get("approval")
    return {
        "version": 1,
        "id": session["id"],
        "kind": session["kind"],
        "revision": session["revision"],
        "title": title,
        "summary": _summary(session["kind"], state),
        "status": str(status) if status is not None else None,
        "payload": state,
        "actions": _actions(session["kind"], state),
    }


def initial_state(kind: str, data: Optional[Dict[str, Any]] = None, *, call_url: str = "") -> Dict[str, Any]:
    if kind not in KINDS:
        raise ExperienceError("unsupported experience kind")
    data = _safe_value(data or {})
    if set(data) - _INPUT_KEYS[kind]:
        raise ExperienceError("experience contains unsupported fields")
    title = _text(data.get("title"), kind.replace("_", " ").title())
    if kind == "connect_four":
        return {"title": title, "board": [""] * 42, "turn": "human", "status": "playing"}
    if kind == "trivia":
        options = _string_list(data.get("options")) or ["Blue", "Green", "Gold"]
        answer = data.get("answer", 0)
        if (
            not isinstance(answer, int)
            or isinstance(answer, bool)
            or answer not in range(len(options))
        ):
            raise ExperienceError("trivia answer is invalid")
        return {"title": title, "question": _text(data.get("question"), "What is Hermes' favorite color?", maximum=512), "options": options, "answer": answer, "answered": False, "score": 0}
    if kind == "dungeon":
        return {"title": title, "scene": _text(data.get("scene"), "The party gathers at the gate.", maximum=512), "log": [], "phase": "explore"}
    if kind == "mission":
        return {"title": title, "items": _records(data.get("items"), allowed={"id", "title", "description", "done"}), "status": "pending"}
    if kind == "creation":
        return {"title": title, "items": _string_list(data.get("items")), "prompt": _text(data.get("prompt"), "Create together", maximum=512)}
    if kind == "pet":
        return {"title": title, "name": _text(data.get("name"), "Party Pal"), "xp": 0, "level": 1, "mood": "happy"}
    if kind == "profile":
        xp, level, streak = data.get("xp", 0), data.get("level", 1), data.get("streak", 0)
        if any(
            not isinstance(value, int)
            or isinstance(value, bool)
            or value < 0
            or value > 1_000_000
            for value in (xp, level, streak)
        ):
            raise ExperienceError("profile values are invalid")
        return {"title": title, "xp": xp, "level": level, "streak": streak}
    if kind == "location_quest":
        return {"title": title, "quest": _text(data.get("quest"), "Explore nearby", maximum=512), "phase": "not_started", "progress": 0}
    if kind == "dashboard":
        return {"title": title, "tasks": _records(data.get("tasks"), allowed={"id", "title", "description", "done"})}
    if kind == "collectible":
        state = {"title": title, "stickers": _records(data.get("stickers"), allowed={"id", "title", "description"}), "selected": None}
        image_url = _public_https_url(
            data.get("collectible_image_url"),
            allowed_hosts=frozenset(("linq.symbaiex.com",)),
        )
        if data.get("collectible_image_url") is not None and not image_url:
            raise ExperienceError("collectible image URL is invalid")
        if image_url:
            state["collectible_image_url"] = image_url
        return state
    if kind == "commerce":
        return {"title": title, "cart": _records(data.get("cart"), allowed={"id", "title", "description", "quantity", "unit_price", "currency"}), "approval": "pending", "note": "Approval only."}
    safe_call_url = _public_https_url(call_url)
    if not safe_call_url:
        return {"title": title, "availability": "unavailable", "reason": "A configured HTTPS call URL is required."}
    return {"title": title, "availability": "ready", "call_url": safe_call_url}


def reduce(kind: str, state: Dict[str, Any], action: Dict[str, Any]) -> Dict[str, Any]:
    """Pure reducer for every supported card type."""
    action = _safe_value(action)
    name = str(action.get("type") or "")
    next_state = json.loads(json.dumps(state))
    if kind == "connect_four" and name == "drop":
        column = action.get("column")
        if not isinstance(column, int) or column not in range(7) or next_state["status"] != "playing":
            raise ExperienceError("invalid connect-four move")
        board = next_state["board"]
        row = next((r for r in range(5, -1, -1) if not board[r * 7 + column]), None)
        if row is None:
            raise ExperienceError("column is full")
        board[row * 7 + column] = "H"
        if _connect_four_winner(board) == "H":
            next_state["status"] = "human_won"
            next_state["turn"] = "complete"
            return _safe_value(next_state)
        if all(board):
            next_state["status"] = "draw"
            next_state["turn"] = "complete"
            return _safe_value(next_state)
        next_state["turn"] = "hermes"
        # Win when possible, block the human's immediate win, then prefer the
        # center. This remains deterministic so retried commands are stable.
        reply = _connect_four_reply(board)
        if reply is not None:
            rr = next(r for r in range(5, -1, -1) if not board[r * 7 + reply])
            board[rr * 7 + reply] = "A"
        if _connect_four_winner(board) == "A":
            next_state["status"] = "hermes_won"
            next_state["turn"] = "complete"
        elif all(board):
            next_state["status"] = "draw"
            next_state["turn"] = "complete"
        else:
            next_state["turn"] = "human"
    elif kind == "trivia" and name == "answer":
        if next_state["answered"]:
            raise ExperienceError("trivia has already been answered")
        choice = action.get("choice")
        if not isinstance(choice, int) or choice not in range(len(next_state["options"])):
            raise ExperienceError("invalid trivia choice")
        next_state["answered"] = True
        next_state["correct"] = choice == next_state["answer"]
        next_state["score"] = int(next_state["correct"])
        next_state.pop("answer", None)
    elif kind == "dungeon" and name == "choose":
        choice = _text(action.get("choice"), "", maximum=512)
        if not choice:
            raise ExperienceError("a dungeon choice is required")
        next_state["log"] = (next_state["log"] + [choice])[-12:]
        next_state["scene"] = choice
    elif kind == "mission" and name == "approve":
        approved = action.get("approved")
        if not isinstance(approved, bool) or next_state.get("status") != "pending":
            raise ExperienceError("mission approval requires a pending mission and a boolean decision")
        next_state["status"] = "approved" if approved else "declined"
    elif kind == "creation" and name == "add":
        item = _text(action.get("item"), "", maximum=512)
        if not item:
            raise ExperienceError("an item is required")
        next_state["items"] = (next_state["items"] + [item])[-24:]
    elif kind == "pet" and name == "care":
        next_state["xp"] += 1
        next_state["level"] = 1 + next_state["xp"] // 5
        next_state["mood"] = _text(action.get("mood"), "happy", maximum=32)
    elif kind == "profile" and name == "progress":
        amount = action.get("amount", 1)
        if not isinstance(amount, int) or amount < 1 or amount > 10:
            raise ExperienceError("invalid profile progress")
        next_state["xp"] += amount
        next_state["level"] = 1 + next_state["xp"] // 10
    elif kind == "location_quest" and name == "progress":
        amount = action.get("amount", 1)
        if not isinstance(amount, int) or amount < 0 or amount > 10:
            raise ExperienceError("invalid quest progress")
        next_state["phase"] = "in_progress"
        next_state["progress"] = min(100, next_state["progress"] + amount)
    elif kind == "dashboard" and name == "toggle":
        task_id = _text(action.get("id"), "", maximum=128)
        for task in next_state["tasks"]:
            if isinstance(task, dict) and str(task.get("id")) == task_id:
                task["done"] = not bool(task.get("done"))
                break
        else:
            raise ExperienceError("unknown task")
    elif kind == "collectible" and name == "select":
        sticker = _text(action.get("id"), "", maximum=128)
        if not any(str(item.get("id")) == sticker for item in next_state["stickers"] if isinstance(item, dict)):
            raise ExperienceError("unknown collectible")
        next_state["selected"] = sticker
    elif kind == "commerce" and name == "approve":
        approved = action.get("approved")
        if not isinstance(approved, bool) or next_state.get("approval") != "pending":
            raise ExperienceError("cart approval requires a pending cart and a boolean decision")
        next_state["approval"] = "approved" if approved else "declined"
    elif kind == "call" and name == "handoff":
        if (
            next_state.get("availability") != "ready"
            or next_state.get("handoff") == "requested"
        ):
            raise ExperienceError("call handoff is unavailable")
        next_state["handoff"] = "requested"
    else:
        raise ExperienceError("unsupported action for this experience")
    return _safe_value(next_state)


class ExperienceStore:
    def __init__(self, path: str, *, secret: Optional[bytes] = None, call_url: str = "") -> None:
        self.path, self.secret, self.call_url = path, secret or secrets.token_bytes(32), call_url
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS experiences (id TEXT PRIMARY KEY, owner_hash TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL, revision INTEGER NOT NULL, updated_at INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS experience_commands (experience_id TEXT NOT NULL, command_id TEXT NOT NULL, request_hash TEXT NOT NULL, receipt TEXT NOT NULL, PRIMARY KEY(experience_id, command_id))")
            columns = {row[1] for row in db.execute("PRAGMA table_info(experience_commands)")}
            if "request_hash" not in columns:
                db.execute("ALTER TABLE experience_commands ADD COLUMN request_hash TEXT NOT NULL DEFAULT ''")
        self._protect_database_files()

    def _protect_database_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(f"{self.path}{suffix}", 0o600)
            except OSError:
                pass

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=2.0)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA busy_timeout=2000")
            self._protect_database_files()
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
            self._protect_database_files()

    def owner_hash(self, chat_id: str) -> str:
        return hmac.new(self.secret, chat_id.encode("utf-8"), hashlib.sha256).hexdigest()

    def create(self, chat_id: str, kind: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        state = initial_state(kind, data, call_url=self.call_url)
        identifier = secrets.token_urlsafe(18)
        with self._connect() as db:
            db.execute("INSERT INTO experiences VALUES (?, ?, ?, ?, ?, ?)", (identifier, self.owner_hash(chat_id), kind, _json(state), 0, _now()))
        return _public({"id": identifier, "kind": kind, "state": state, "revision": 0})

    def _load(self, identifier: str) -> Dict[str, Any]:
        with self._connect() as db:
            row = db.execute("SELECT id, owner_hash, kind, state, revision FROM experiences WHERE id = ?", (identifier,)).fetchone()
        if not row:
            raise NotFound("experience not found")
        return {"id": row[0], "owner_hash": row[1], "kind": row[2], "state": json.loads(row[3]), "revision": row[4]}

    def read(self, identifier: str, chat_id: Optional[str] = None) -> Dict[str, Any]:
        session = self._load(identifier)
        if chat_id is not None and not hmac.compare_digest(session["owner_hash"], self.owner_hash(chat_id)):
            raise OwnershipDenied("experience belongs to a different chat")
        return _public(session)

    def advance(self, identifier: str, chat_id: Optional[str], action: Dict[str, Any], *, revision: int, command_id: str) -> Dict[str, Any]:
        if not command_id or len(command_id) > 128:
            raise ExperienceError("a bounded command id is required")
        request_hash = hashlib.sha256(_json({"revision": revision, "action": action}).encode("utf-8")).hexdigest()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT owner_hash, kind, state, revision FROM experiences WHERE id = ?", (identifier,)).fetchone()
            if not row:
                raise NotFound("experience not found")
            if chat_id is not None and not hmac.compare_digest(row[0], self.owner_hash(chat_id)):
                raise OwnershipDenied("experience belongs to a different chat")
            cached = db.execute("SELECT request_hash, receipt FROM experience_commands WHERE experience_id = ? AND command_id = ?", (identifier, command_id)).fetchone()
            if cached:
                if not hmac.compare_digest(cached[0], request_hash):
                    raise ExperienceError("command id was reused for a different action")
                return json.loads(cached[1])
            if row[3] != revision:
                raise RevisionConflict("experience changed; refresh and try again")
            session = {"id": identifier, "kind": row[1], "state": json.loads(row[2]), "revision": row[3] + 1}
            session["state"] = reduce(session["kind"], session["state"], action)
            receipt = _public(session)
            db.execute("UPDATE experiences SET state = ?, revision = ?, updated_at = ? WHERE id = ?", (_json(session["state"]), session["revision"], _now(), identifier))
            db.execute("INSERT INTO experience_commands (experience_id, command_id, request_hash, receipt) VALUES (?, ?, ?, ?)", (identifier, command_id, request_hash, _json(receipt)))
        return receipt


def public_headers() -> Dict[str, str]:
    return {"Cache-Control": "no-store", "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"}


def render_html(session: Dict[str, Any]) -> str:
    title = escape(str(session.get("title") or session["kind"]))
    body = escape(json.dumps(session.get("payload") or {}, ensure_ascii=False, indent=2))
    return f'<!doctype html><meta charset="utf-8"><title>{title}</title><style>body{{font-family:system-ui;margin:2rem}}pre{{white-space:pre-wrap}}</style><h1>{title}</h1><pre>{body}</pre>'
