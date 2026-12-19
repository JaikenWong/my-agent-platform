import unittest
from unittest.mock import patch

from local_model import merge_stream


class StreamingTest(unittest.TestCase):
    def test_argument_fragments_do_not_count_as_first_text(self):
        def call(name, args, end=None):
            delta = {"tool_calls": [{"index": 0, "function": {"name": name, "arguments": args}}]}
            return {"choices": [{"delta": delta, "finish_reason": end}]}

        result = merge_stream([call("lab_", '{"code":'), call("lookup", '"Q95"}', "tool_calls")])
        self.assertIsNone(result["first_text"])
        tool = result["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual(tool["function"], {"name": "lab_lookup", "arguments": '{"code":"Q95"}'})

    def test_content_only_and_trailing_usage(self):
        items = [
            {"choices": [{"delta": {"reasoning_content": "hidden"}}]},
            {"choices": [{"delta": {"content": "答"}}]},
            {"choices": [{"delta": {"content": "案"}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 123}},
        ]
        with patch("local_model.monotonic", return_value=3.2) as clock:
            result = merge_stream(items)
            clock.assert_called_once()
        self.assertEqual(result["first_text"], 3.2)
        self.assertEqual(result["usage"]["prompt_tokens"], 123)
        self.assertEqual(result["choices"][0]["message"]["content"], "答案")
        self.assertNotIn("hidden", repr(result))

    def test_truncated_stream(self):
        with self.assertRaisesRegex(ValueError, "incomplete"):
            merge_stream([{"choices": [{"delta": {"content": "partial"}}]}])
