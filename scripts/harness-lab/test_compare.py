"""Exercise the live protocol without credentials, network or installed harnesses."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import compare


def response(code=None, answer="已发货", usage=None):
    message = {"content": answer}
    if code:
        function = {"name": "lab_lookup", "arguments": json.dumps({"code": code})}
        message = {"tool_calls": [{"function": function}]}
    return {"choices": [{"message": message, "finish_reason": "tool_calls" if code else "stop"}],
            "usage": usage}


class CompareTest(unittest.TestCase):
    def trial(self, *responses, case="lookup"):
        return compare.Trial(case, "local", {}, Mock(side_effect=responses))

    def test_model_chooses_tool_and_sees_result(self):
        usage = {"prompt_tokens": 11, "completion_tokens": 3}
        trial = self.trial(response("Q95", usage=usage), response(usage=usage))
        first = [trial.message]
        self.assertEqual(trial.predict(first), {"lookup": "Q95"})
        second = first + [trial.lookup("Q95")]
        self.assertEqual(trial.predict(second), {"response": "已发货"})
        self.assertEqual(trial.provider.call_args.args[0][-1]["content"], "Q95/已发货")
        trial.check({"calls": [first, second], "reply": "已发货", "lookups": ["Q95"]})
        self.assertEqual((trial.metrics["input_tokens"], trial.metrics["output_tokens"]), (22, 6))
        with self.assertRaisesRegex(compare.Failure, "context_mismatch"):
            trial.predict(second)
        self.assertEqual(trial.provider.call_count, 2)

    def test_context_leak_never_reaches_provider(self):
        trial = self.trial()
        with self.assertRaisesRegex(compare.Failure, "context_mismatch"):
            trial.predict(["foreign", trial.message])
        trial.provider.assert_not_called()

    def test_forbidden_and_wrong_tool_calls_never_dispatched(self):
        for case, code in [("deny", "Q00"), ("clarify", "Q95"), ("lookup", "Q96")]:
            trial = self.trial(response(code), case=case)
            with self.assertRaises(compare.Failure):
                trial.predict([trial.message])
            self.assertEqual(trial.metrics["tool_calls"], 0)

    def test_guessing_correct_answer_is_not_a_pass(self):
        trial = self.trial(response())
        trial.predict([trial.message])
        with self.assertRaisesRegex(compare.Failure, "missing_tool"):
            trial.check({"reply": "已发货", "calls": trial.calls, "lookups": []})

    def test_missing_order_and_duplicate_dispatch(self):
        trial = self.trial(response("Q96"), response(answer="无记录"), case="missing")
        trial.predict([trial.message])
        self.assertEqual(trial.lookup("Q96"), "Q96/无记录")
        with self.assertRaisesRegex(compare.Failure, "unexpected_dispatch"):
            trial.lookup("Q96")
        trial.predict([trial.message, "Q96/无记录"])
        trial.check({"reply": "无记录", "calls": trial.calls, "lookups": ["Q96"]})
        self.assertIsNone(trial.metrics["input_tokens"])

    def test_missing_usage_is_not_zero(self):
        self.assertIsNone(compare.tokens([{"total": 24}, {}], "total"))
        self.assertEqual(compare.tokens([{"total": 0}], "total"), 0)

    def test_provider_failure_is_sanitized(self):
        with patch("compare.HTTPSConnection") as connection:
            resp = connection.return_value.getresponse.return_value
            resp.status = 429
            with self.assertRaisesRegex(compare.Failure, "^model_http_429$"):
                compare.complete("", [])
            resp.read.assert_not_called()
            connection.return_value.request.assert_called_once()

    def test_live_cap_and_missing_credentials_abort_before_execution(self):
        for env, extra in [({}, []), ({"DEEPSEEK_API_KEY": "unused"}, ["--repeat", "2"])]:
            with patch.dict(os.environ, env, clear=True), patch("compare.evaluate") as runner, \
                    patch.object(sys, "argv", ["compare", "--live", "--export", "out.json", *extra]), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                try:
                    compare.main()
                finally:
                    runner.assert_not_called()

    def test_replay_export_no_external_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            args = ["compare", "--export", str(path), "--only", "pi", "--sandbox", "local"]
            with patch.object(sys, "argv", args), patch.dict(os.environ), patch("compare.complete") as send, \
                    patch("compare.evaluate", return_value={"passed": True,"elapsed_ms": 1}) as runner, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(compare.main(), 0)
                runner.assert_called_once_with("pi", "local", "lookup", None)
                send.assert_not_called()
                self.assertEqual(json.loads(path.read_text())["model"], "replay")
