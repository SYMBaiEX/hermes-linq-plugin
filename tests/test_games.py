"""Protocol and game-logic coverage for the shared iMessage tic-tac-toe URL."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("linq_games_test", ROOT / "games.py")
games = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = games
assert SPEC.loader
SPEC.loader.exec_module(games)


class GameURLTest(unittest.TestCase):
    def test_round_trip_matches_swift_url_shape(self):
        state = games.GameState(("x", "o", None, None, "x", None, None, None, "o"), "x")
        encoded = games.encode_tic_tac_toe_url(state)
        self.assertEqual(encoded, "https://linq.symbaiex.com/linq/apps/tic-tac-toe?v=1&board=xo--x---o&turn=x")
        self.assertEqual(games.decode_tic_tac_toe_url(encoded), state)

    def test_rejects_duplicate_unknown_and_malformed_urls(self):
        cases = (
            "https://linq.symbaiex.com/linq/apps/tic-tac-toe?v=1&board=---------&turn=x&turn=x",
            "https://linq.symbaiex.com/linq/apps/tic-tac-toe?v=1&board=---------&turn=x&extra=1",
            "http://linq.symbaiex.com/linq/apps/tic-tac-toe?v=1&board=---------&turn=x",
            "https://linq.symbaiex.com/linq/apps/tic-tac-toe?v=1&board=---------&turn=x#fragment",
            "https://linq.symbaiex.com/linq/apps/tic-tac-toe?v=1&board=--------z&turn=x",
        )
        for value in cases:
            with self.subTest(value=value), self.assertRaises(games.GameError):
                games.decode_tic_tac_toe_url(value)


class GameStateTest(unittest.TestCase):
    def test_rejects_invalid_counts_winners_and_turns(self):
        invalid = (
            (("o",) + (None,) * 8, "x"),
            (("x", "x", "x", "o", "o", "o", None, None, None), "x"),
            (("x", "x", "x", "o", "o", None, None, None, None), "x"),
            (("x", None, None, None, None, None, None, None, None), "x"),
        )
        for board, turn in invalid:
            with self.subTest(board=board), self.assertRaises(games.GameError):
                games.GameState(board, turn)

    def test_legal_moves_and_immutable_play(self):
        state = games.GameState.empty()
        moved = state.play(4)
        self.assertEqual(state.legal_moves(), tuple(range(9)))
        self.assertEqual(moved.board[4], "x")
        self.assertEqual(moved.turn, "o")
        self.assertNotEqual(state, moved)
        with self.assertRaises(games.GameError):
            moved.play(4)


class MinimaxTest(unittest.TestCase):
    def test_o_takes_wins_and_blocks(self):
        winning = games.GameState(("o", "o", None, "x", "x", None, "x", None, None), "o")
        blocking = games.GameState(("x", "x", None, "o", None, None, None, None, None), "o")
        self.assertEqual(games.optimal_o_move(winning), 2)
        self.assertEqual(games.optimal_o_move(blocking), 2)

    def test_optimal_o_never_loses_from_empty_game(self):
        def x_can_force_win(state):
            if state.winner == "x":
                return True
            if state.winner == "o" or state.is_draw:
                return False
            if state.turn == "o":
                return x_can_force_win(state.play(games.optimal_o_move(state)))
            return any(x_can_force_win(state.play(move)) for move in state.legal_moves())

        self.assertFalse(x_can_force_win(games.GameState.empty()))

    def test_equivalent_positions_reuse_memoized_search(self):
        state = games.GameState(("x", None, None, None, None, None, None, None, None), "o")
        games._minimax_score.cache_clear()

        self.assertEqual(games.optimal_o_move(state), 4)
        after_first = games._minimax_score.cache_info()
        equivalent = games.GameState(tuple(state.board), state.turn)
        self.assertEqual(games.optimal_o_move(equivalent), 4)
        after_second = games._minimax_score.cache_info()

        self.assertGreater(after_first.misses, 0)
        self.assertEqual(after_second.misses, after_first.misses)
        self.assertGreaterEqual(after_second.hits, after_first.hits + len(state.legal_moves()))


class RenderingTest(unittest.TestCase):
    def test_html_is_static_and_escaped(self):
        state = games.GameState.empty()
        html = games.render_tic_tac_toe_html(state)
        self.assertIn("Tic-Tac-Toe", html)
        self.assertNotIn("<script", html)
        self.assertEqual(games.tic_tac_toe_layout(state)["subcaption"], "X's turn")


if __name__ == "__main__":
    unittest.main()
