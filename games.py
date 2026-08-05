"""Pure, protocol-compatible helpers for the public LINQ tic-tac-toe card."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from html import escape
from typing import Optional, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit


TIC_TAC_TOE_URL = "https://linq.symbaiex.com/linq/apps/tic-tac-toe"
_LINES = ((0, 1, 2), (3, 4, 5), (6, 7, 8), (0, 3, 6), (1, 4, 7), (2, 5, 8), (0, 4, 8), (2, 4, 6))


class GameError(ValueError):
    """A game URL or move did not satisfy the shared game protocol."""


def _winner(board: Sequence[Optional[str]], mark: str) -> bool:
    return any(all(board[index] == mark for index in line) for line in _LINES)


@dataclass(frozen=True)
class GameState:
    """Immutable state validated with the same rules as the Swift extension."""

    board: tuple[Optional[str], ...]
    turn: str

    def __post_init__(self) -> None:
        if len(self.board) != 9 or self.turn not in ("x", "o"):
            raise GameError("invalid board")
        if any(cell not in (None, "x", "o") for cell in self.board):
            raise GameError("invalid board")
        x_count, o_count = self.board.count("x"), self.board.count("o")
        if x_count != o_count and x_count != o_count + 1:
            raise GameError("invalid board")
        x_wins, o_wins = _winner(self.board, "x"), _winner(self.board, "o")
        if (x_wins and o_wins) or (x_wins and x_count != o_count + 1) or (o_wins and x_count != o_count):
            raise GameError("invalid board")
        if self.turn != ("x" if x_count == o_count else "o"):
            raise GameError("invalid board")

    @classmethod
    def empty(cls) -> "GameState":
        return cls((None,) * 9, "x")

    @property
    def winner(self) -> Optional[str]:
        return next((mark for mark in ("x", "o") if _winner(self.board, mark)), None)

    @property
    def is_draw(self) -> bool:
        return self.winner is None and all(cell is not None for cell in self.board)

    @property
    def is_finished(self) -> bool:
        return self.winner is not None or self.is_draw

    @property
    def status(self) -> str:
        if self.winner:
            return f"{self.winner.upper()} won"
        if self.is_draw:
            return "Draw"
        return f"{self.turn.upper()}'s turn"

    def legal_moves(self) -> tuple[int, ...]:
        return () if self.is_finished else tuple(index for index, cell in enumerate(self.board) if cell is None)

    def play(self, index: int) -> "GameState":
        if not isinstance(index, int) or isinstance(index, bool) or index not in range(9):
            raise GameError("invalid move")
        if self.is_finished:
            raise GameError("game finished")
        if self.board[index] is not None:
            raise GameError("occupied square")
        board = list(self.board)
        board[index] = self.turn
        return GameState(tuple(board), "o" if self.turn == "x" else "x")


def encode_tic_tac_toe_url(state: GameState) -> str:
    board = "".join(cell or "-" for cell in state.board)
    return f"{TIC_TAC_TOE_URL}?{urlencode([('v', '1'), ('board', board), ('turn', state.turn)])}"


def decode_tic_tac_toe_url(value: str) -> GameState:
    try:
        parts = urlsplit(value)
    except (TypeError, ValueError) as exc:
        raise GameError("invalid board") from exc
    base = urlsplit(TIC_TAC_TOE_URL)
    if (parts.scheme, parts.netloc, parts.path, parts.fragment) != (base.scheme, base.netloc, base.path, ""):
        raise GameError("invalid board")
    try:
        items = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
    except ValueError as exc:
        raise GameError("invalid board") from exc
    if len(items) != 3 or {name for name, _ in items} != {"v", "board", "turn"}:
        raise GameError("invalid board")
    values = dict(items)
    if values["v"] != "1" or len(values["board"]) != 9 or values["turn"] not in ("x", "o"):
        raise GameError("invalid board")
    board: list[Optional[str]] = []
    for cell in values["board"]:
        if cell == "-":
            board.append(None)
        elif cell in ("x", "o"):
            board.append(cell)
        else:
            raise GameError("invalid board")
    return GameState(tuple(board), values["turn"])


@lru_cache(maxsize=None)
def _minimax_score(board: tuple[Optional[str], ...], turn: str) -> int:
    """Memoized score for a valid immutable position (O maximizes, X minimizes)."""
    position = GameState(board, turn)
    if position.winner == "o":
        return 1
    if position.winner == "x":
        return -1
    if position.is_draw:
        return 0
    scores = [
        _minimax_score(next_state.board, next_state.turn)
        for next_state in (position.play(move) for move in position.legal_moves())
    ]
    return max(scores) if position.turn == "o" else min(scores)


def optimal_o_move(state: GameState) -> int:
    """Return the first equally optimal O move; never select a losing line."""
    if state.is_finished or state.turn != "o":
        raise GameError("expected unfinished O turn")
    moves = state.legal_moves()

    def score_move(move: int) -> int:
        next_state = state.play(move)
        return _minimax_score(next_state.board, next_state.turn)

    return max(moves, key=score_move)


def compact_board(state: GameState) -> str:
    return "".join((cell or "-").upper() for cell in state.board)


def tic_tac_toe_layout(state: GameState) -> dict[str, str]:
    return {"caption": "Tic-Tac-Toe", "subcaption": state.status, "trailing_caption": compact_board(state)}


def tic_tac_toe_fallback_text(state: GameState) -> str:
    return f"Tic-tac-toe: {state.status}."


def render_tic_tac_toe_html(state: GameState) -> str:
    """Safe static fallback for clients without the Messages extension."""
    cells = "".join(f'<span>{escape((cell or "").upper())}</span>' for cell in state.board)
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\"><title>Tic-Tac-Toe</title>"
        "<style>body{font-family:system-ui;text-align:center;margin:2rem;color:#111}.board{display:grid;grid-template-columns:repeat(3,3rem);gap:.25rem;justify-content:center}.board span{border:1px solid #777;height:3rem;display:grid;place-items:center;font-size:1.5rem}</style>"
        f"</head><body><h1>Tic-Tac-Toe</h1><p>{escape(state.status)}</p><div class=\"board\">{cells}</div></body></html>"
    )
