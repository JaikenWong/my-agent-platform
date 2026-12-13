"""Check the synthetic tool and its workspace lifecycle without Docker or macOS."""

import unittest

import sandbox


class SandboxTest(unittest.TestCase):
    def test_lookup_then_fresh_workspace(self):
        for _ in range(2):
            with sandbox.worker("local", sandbox.prepare("local")) as child:
                self.assertEqual(sandbox.lookup(child, "Q95", False), "Q95/已发货")
                self.assertEqual(sandbox.lookup(child, "Q95", True), "Q95/已发货")

    def test_reject_unexpected_argument_before_dispatch(self):
        with self.assertRaises(ValueError):
            sandbox.lookup(None, "other", False)

    def test_reject_false_warm_result(self):
        with sandbox.worker("local", sandbox.prepare("local")) as child:
            with self.assertRaises(ValueError):
                sandbox.lookup(child, "Q95", True)

    def test_unknown_backend_never_falls_back_to_local(self):
        with self.assertRaises(ValueError):
            sandbox.prepare("unknown")
