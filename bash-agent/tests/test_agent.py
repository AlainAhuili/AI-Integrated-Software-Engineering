import json
import os
import tempfile
import unittest
from pathlib import Path

from bashagent.agent import Agent
from bashagent.llm import LLMError, LocalLLM, parse_text_tool_calls
from bashagent.tools import Approval, ToolRunner

from tests.fake_server import FakeModelServer, answer, tool_call


class RecordingApprover:
    def __init__(self, *decisions):
        self.decisions = list(decisions)
        self.asked = []

    def __call__(self, title, details, reason):
        self.asked.append((title, details))
        return self.decisions.pop(0) if self.decisions else Approval(False)


class AgentTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.audit = self.dir / "audit.log"
        self.server = FakeModelServer().__enter__()

    def tearDown(self):
        self.server.__exit__(None, None, None)
        self.tmp.cleanup()

    def make_agent(self, approver=None, **runner_kw):
        self.approver = approver or RecordingApprover()
        runner = ToolRunner(self.approver, cwd=str(self.dir), audit_log=self.audit, timeout=5, **runner_kw)
        llm = LocalLLM(self.server.url, "qwen2.5:7b", timeout=10)
        return Agent(llm, runner, max_steps=5)

    def tool_results(self, request_index):
        msgs = self.server.requests[request_index]["messages"]
        return [m["content"] for m in msgs if m["role"] == "tool"]

    def audit_entries(self):
        return [json.loads(line) for line in self.audit.read_text().splitlines()] if self.audit.exists() else []


class AgentLoopTest(AgentTestCase):
    def test_runs_a_read_only_command_and_returns_the_final_answer(self):
        self.server.replies = [tool_call("run_command", {"command": "echo hello-from-shell"}), answer("It printed hello.")]
        agent = self.make_agent()

        result = agent.ask("say hello")

        self.assertEqual(result, "It printed hello.")
        self.assertEqual(self.approver.asked, [], "read-only commands must not ask for approval")
        self.assertIn("hello-from-shell", self.tool_results(1)[0])
        self.assertIn("exit_code: 0", self.tool_results(1)[0])
        # The tool schemas are sent to the model on every request.
        self.assertEqual({t["function"]["name"] for t in self.server.requests[0]["tools"]},
                         {"run_command", "read_file", "write_file"})

    def test_asks_before_a_modifying_command_and_respects_a_refusal(self):
        target = self.dir / "doomed.txt"
        target.write_text("keep me")
        self.server.replies = [tool_call("run_command", {"command": f"rm {target}"}), answer("Okay, I left it.")]
        agent = self.make_agent(RecordingApprover(Approval(False)))

        agent.ask("delete the file")

        self.assertTrue(target.exists(), "declined command must not run")
        self.assertEqual(self.approver.asked, [("Run command", f"rm {target}")])
        self.assertIn("declined", self.tool_results(1)[0])
        self.assertEqual(self.audit_entries()[-1]["approved"], False)

    def test_runs_a_modifying_command_once_approved(self):
        target = self.dir / "doomed.txt"
        target.write_text("bye")
        self.server.replies = [tool_call("run_command", {"command": f"rm {target}"}), answer("Deleted.")]
        agent = self.make_agent(RecordingApprover(Approval(True, f"rm {target}")))

        agent.ask("delete the file")

        self.assertFalse(target.exists())
        self.assertEqual(self.audit_entries()[-1]["exit_code"], 0)

    def test_never_runs_a_blocked_command_and_never_asks(self):
        self.server.replies = [tool_call("run_command", {"command": "rm -rf /"}), answer("I won't do that.")]
        agent = self.make_agent(RecordingApprover(Approval(True)))

        agent.ask("wipe everything")

        self.assertEqual(self.approver.asked, [])
        self.assertIn("Refused", self.tool_results(1)[0])
        self.assertEqual(self.audit_entries()[-1]["verdict"], "blocked")

    def test_a_user_edit_cannot_turn_into_a_blocked_command(self):
        self.server.replies = [tool_call("run_command", {"command": "rm old.log"}), answer("ok")]
        agent = self.make_agent(RecordingApprover(Approval(True, "rm -rf /")))

        agent.ask("clean up")

        self.assertIn("edited command is blocked", self.tool_results(1)[0])

    def test_falls_back_to_json_tool_calls_written_as_text(self):
        self.server.replies = [
            answer('```json\n{"name": "run_command", "arguments": {"command": "echo via-text"}}\n```'),
            answer("Done via text protocol."),
        ]
        agent = self.make_agent()

        result = agent.ask("try it")

        self.assertEqual(result, "Done via text protocol.")
        last_user = [m for m in self.server.requests[1]["messages"] if m["role"] == "user"][-1]
        self.assertIn("via-text", last_user["content"])

    def test_stops_after_the_step_limit(self):
        self.server.replies = [tool_call("run_command", {"command": "true"}, f"c{i}") for i in range(5)]
        agent = self.make_agent()

        self.assertIn("Stopped after 5 steps", agent.ask("loop forever"))

    def test_keeps_conversation_history_between_requests_until_reset(self):
        self.server.replies = [answer("first"), answer("second")]
        agent = self.make_agent()
        agent.ask("one")
        agent.ask("two")
        roles = [m["role"] for m in self.server.requests[1]["messages"]]
        self.assertEqual(roles, ["system", "user", "assistant", "user"])
        agent.reset()
        self.assertEqual(len(agent.messages), 1)


class ToolRunnerTest(AgentTestCase):
    def runner(self, approver=None, **kw):
        self.approver = approver or RecordingApprover()
        return ToolRunner(self.approver, cwd=str(self.dir), audit_log=self.audit, timeout=2, **kw)

    def test_cd_changes_the_working_directory_for_later_commands(self):
        (self.dir / "sub").mkdir()
        r = self.runner()
        self.assertIn("exit_code: 0", r.run_command("cd sub"))
        self.assertEqual(r.run_command("pwd").splitlines()[-1], str(self.dir / "sub"))
        self.assertIn("No such directory", r.run_command("cd missing"))

    def test_reports_non_zero_exit_codes(self):
        self.assertIn("exit_code: 2", self.runner().run_command("ls /definitely/not/here"))

    def test_times_out_long_commands_and_kills_their_children(self):
        marker = self.dir / "survived"
        cmd = f"(sleep 3 && touch {marker}) & sleep 5"
        r = self.runner(RecordingApprover(Approval(True, cmd)))
        self.assertIn("Timed out", r.run_command(cmd))
        import time
        time.sleep(1.5)
        self.assertFalse(marker.exists(), "background child kept running after the timeout")

    def test_truncates_huge_output(self):
        out = self.runner(max_output_chars=500).run_command("seq 1 100000")
        self.assertIn("characters omitted", out)
        self.assertLess(len(out), 700)

    def test_write_file_always_needs_approval(self):
        r = self.runner(RecordingApprover(Approval(True)))
        self.assertIn("Wrote", r.write_file("notes/todo.txt", "buy milk"))
        self.assertEqual((self.dir / "notes" / "todo.txt").read_text(), "buy milk")
        self.assertTrue(self.approver.asked[0][0].startswith("Create file"))

        r = self.runner(RecordingApprover(Approval(False)))
        self.assertIn("declined", r.write_file("notes/todo.txt", "changed"))
        self.assertEqual((self.dir / "notes" / "todo.txt").read_text(), "buy milk")

    def test_read_file_reads_text_and_rejects_binary(self):
        (self.dir / "a.txt").write_text("hello")
        (self.dir / "b.bin").write_bytes(b"\x00\x01\x02")
        r = self.runner()
        self.assertEqual(r.read_file("a.txt"), "hello")
        self.assertIn("binary", r.read_file("b.bin"))
        self.assertIn("not a file", r.read_file("missing.txt"))

    def test_confirm_all_asks_even_for_read_only_commands(self):
        r = self.runner(RecordingApprover(Approval(False)), confirm_all=True)
        self.assertIn("declined", r.run_command("ls"))

    def test_dry_run_executes_nothing(self):
        r = self.runner(RecordingApprover(Approval(True, "touch made.txt")), dry_run=True)
        self.assertIn("Dry run", r.run_command("touch made.txt"))
        self.assertFalse((self.dir / "made.txt").exists())

    def test_unknown_tools_and_bad_arguments_are_reported_not_raised(self):
        r = self.runner()
        self.assertIn("unknown tool", r.run("format_disk", {}))
        self.assertIn("not valid JSON", r.run("run_command", {"_invalid_json": "{oops"}))


class LocalLLMTest(AgentTestCase):
    def test_lists_models(self):
        self.assertEqual(LocalLLM(self.server.url, "x").check(), ["qwen2.5:7b"])

    def test_unreachable_server_gives_a_helpful_error(self):
        with self.assertRaisesRegex(LLMError, "Cannot reach"):
            LocalLLM("http://127.0.0.1:9/v1", "x").check()

    def test_server_errors_are_wrapped(self):
        with self.assertRaisesRegex(LLMError, "HTTP 500"):
            LocalLLM(self.server.url, "x").chat([{"role": "user", "content": "hi"}], [])

    def test_parse_text_tool_calls(self):
        known = {"run_command"}
        self.assertEqual(parse_text_tool_calls('{"name": "run_command", "arguments": {"command": "ls"}}', known)[0].arguments,
                         {"command": "ls"})
        self.assertEqual(parse_text_tool_calls('{"tool": "run_command", "parameters": "{\\"command\\": \\"pwd\\"}"}', known)[0]
                         .arguments, {"command": "pwd"})
        self.assertEqual(parse_text_tool_calls('{"name": "evil", "arguments": {}}', known), [])
        self.assertEqual(parse_text_tool_calls("Just a normal answer.", known), [])


if __name__ == "__main__":
    unittest.main()
