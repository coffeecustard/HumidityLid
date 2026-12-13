"""Runs the JavaScript helper tests (tests/app_js.test.js) when Node.js is installed."""

import os
import shutil
import subprocess
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


@unittest.skipUnless(shutil.which("node"), "Node.js not installed")
class PageHelpersTest(unittest.TestCase):
    def test_node_suite(self):
        result = subprocess.run(["node", "--test", os.path.join(HERE, "app_js.test.js")],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
