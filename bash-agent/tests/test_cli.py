import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.fake_server import FakeModelServer, answer, tool_call

PROJECT = Path(__file__).resolve().parent.parent


class CliTest(unittest.TestCase):
    """Runs the real `python -m bashagent` process against a fake model server."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.server = FakeModelServer().__enter__()

    def tearDown(self):
        self.server.__exit__(None, None, None)
        self.tmp.cleanup()

    def run_cli(self, *args, stdin=""):
        env = {**os.environ, "BASHAGENT_BASE_URL": self.server.url, "NO_COLOR": "1",
               "BASHAGENT_AUDIT_LOG": str(Path(self.tmp.name) / "audit.log"), "PYTHONPATH": str(PROJECT)}
        return subprocess.run([sys.executable, "-m", "bashagent", *args], input=stdin, capture_output=True,
                              text=True, cwd=self.tmp.name, env=env, timeout=30)

    def test_one_shot_request_prints_the_answer(self):
        self.server.replies = [tool_call("run_command", {"command": "echo 42"}), answer("The answer is 42.")]
        proc = self.run_cli("what", "is", "the", "answer")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("The answer is 42.", proc.stdout)
        self.assertIn("$ echo 42", proc.stderr)
        self.assertEqual(self.server.requests[0]["messages"][-1]["content"], "what is the answer")

    def test_without_a_terminal_modifying_commands_are_declined(self):
        target = Path(self.tmp.name) / "keep.txt"
        target.write_text("x")
        self.server.replies = [tool_call("run_command", {"command": "rm keep.txt"}), answer("Could not delete.")]
        proc = self.run_cli("delete keep.txt")
        self.assertTrue(target.exists())
        self.assertIn("Declined automatically", proc.stderr)

    def test_reads_the_request_from_stdin_when_piped(self):
        self.server.replies = [answer("piped ok")]
        proc = self.run_cli(stdin="check disk space\n")
        self.assertIn("piped ok", proc.stdout)
        self.assertEqual(self.server.requests[0]["messages"][-1]["content"], "check disk space")

    def test_missing_model_tells_the_user_how_to_get_it(self):
        proc = self.run_cli("-m", "llama3.1:8b", "hi")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("ollama pull llama3.1:8b", proc.stderr)

    def test_unreachable_server_exits_with_a_hint(self):
        proc = self.run_cli("--base-url", "http://127.0.0.1:9/v1", "hi")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("ollama serve", proc.stderr)


if __name__ == "__main__":
    unittest.main()
