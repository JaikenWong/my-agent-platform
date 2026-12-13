"""Negative controls for the offline evaluator. No harness dependencies required."""

import unittest

from run import check


class CheckTest(unittest.TestCase):
    def test_other_thread_leaked_despite_correct_reply(self):
        turn = {"message": "tell me", "response": "B"}
        row = {"reply": "B", "calls": [["private A", "tell me"]], "lookups": []}
        self.assertEqual(check(turn, [], row), ["calls"])

    def test_history_lost_despite_correct_reply(self):
        turn = {"message": "repeat", "response": "A"}
        row = {"reply": "A", "calls": [["repeat"]], "lookups": []}
        self.assertEqual(check(turn, ["remember A", "ok"], row), ["calls"])

    def test_tool_result_lost_despite_correct_reply(self):
        turn = {"message": "find", "lookup": "Q95", "response": "已发货"}
        row = {"reply": "已发货", "calls": [["find"], ["find"]], "lookups": ["Q95"]}
        self.assertEqual(check(turn, [], row), ["calls"])

    def test_double_dispatch(self):
        turn = {"message": "find", "lookup": "Q95", "response": "已发货"}
        row = {"reply": "已发货", "calls": [["find"], ["find", "Q95/已发货"]], "lookups": ["Q95", "Q95"]}
        self.assertEqual(check(turn, [], row), ["lookups"])
