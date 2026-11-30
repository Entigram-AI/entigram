import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from entigram.agent_hooks import install_agent_hooks
from entigram.hook_launcher import hook_launcher_command
from entigram.injector import inject_entigram_manifest
from entigram.task_context import prepare_task


class TestHookLauncher(unittest.TestCase):
    def test_absolute_launcher_is_quoted_without_resolving_stable_symlinks(self):
        launcher = "/opt/a user's tools/bin/etg"
        with patch("entigram.hook_launcher.shutil.which", return_value=launcher):
            self.assertEqual(shlex.split(hook_launcher_command()), [launcher])

    def test_missing_or_relative_launcher_uses_isolated_installing_interpreter(self):
        for candidate in (None, "./etg"):
            with self.subTest(candidate=candidate), patch(
                "entigram.hook_launcher.shutil.which", return_value=candidate
            ):
                self.assertEqual(shlex.split(hook_launcher_command()), [
                    os.path.abspath(sys.executable), "-I", "-B", "-m",
                    "entigram.cli_runner.etg_cli",
                ])

    def test_missing_launcher_and_runtime_fail_installation(self):
        with patch("entigram.hook_launcher.shutil.which", return_value=None), patch(
            "entigram.hook_launcher.sys.executable", ""
        ):
            with self.assertRaises(RuntimeError):
                hook_launcher_command()

    @unittest.skipIf(os.name == "nt", "Exercises the native POSIX hook shell")
    def test_real_hooks_under_minimal_path_keep_session_and_write_gates(self):
        # Exercise both installation paths, all providers, real /bin/sh and the
        # actual CLI. No write tool is executed: the hook decisions are checked.
        for fallback in (False, True):
            for runtime in ("antigravity", "codex", "claude"):
                with self.subTest(fallback=fallback, runtime=runtime), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp) / "project's workspace"
                    root.mkdir()
                    self.assertTrue(inject_entigram_manifest(str(root), ["Entigram Schemas"], runtime))
                    (root / "schema.lds").write_text("ENTITY: Item {\n id UUID PK\n}\n")
                    with patch("entigram.hook_launcher.shutil.which", return_value=None) if fallback else patch(
                        "entigram.hook_launcher.shutil.which", wraps=__import__("shutil").which
                    ):
                        install_agent_hooks(root, engine=runtime)
                    path = {"antigravity": ".agents/hooks.json", "codex": ".codex/hooks.json",
                            "claude": ".claude/settings.json"}[runtime]
                    config = json.loads((root / path).read_text())
                    events = config["entigram-session-gate"] if runtime == "antigravity" else config["hooks"]
                    def command(event):
                        group = events[event][0]
                        return group["command"] if "command" in group else group["hooks"][0]["command"]
                    session = "launcher-session"
                    write = ({"conversationId": session, "toolCall": {"name": "write_to_file",
                              "args": {"AbsolutePath": str(root / "never-written.txt")}}}
                             if runtime == "antigravity" else {"session_id": session,
                              "tool_name": "Write", "tool_input": {"file_path": str(root / "never-written.txt")}})
                    env = dict(os.environ, PATH="/usr/bin:/bin", PYTHONDONTWRITEBYTECODE="1")
                    if fallback:
                        shadow = root / "entigram"
                        shadow.mkdir()
                        (shadow / "__init__.py").write_text("raise RuntimeError('untrusted workspace package imported')\n")
                        env["PYTHONPATH"] = str(root)
                    def run(event, payload):
                        result = subprocess.run(["/bin/sh", "-c", command(event)], input=json.dumps(payload),
                                                text=True, capture_output=True, cwd=root, env=env, timeout=20)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        return json.loads(result.stdout)
                    denied = run("PreToolUse", write)
                    self.assertEqual(denied.get("decision") if runtime == "antigravity" else
                                     denied["hookSpecificOutput"]["permissionDecision"], "deny")
                    run("PreInvocation" if runtime == "antigravity" else "SessionStart",
                        {"conversationId": session, "session_id": session})
                    prepare_task(root, task_id="launcher-regression", description="Inspect the hook fixture")
                    allowed = run("PreToolUse", write)
                    if runtime == "antigravity":
                        self.assertEqual(allowed["decision"], "allow", allowed)
                    else:
                        self.assertEqual(allowed, {})
                    self.assertFalse((root / "never-written.txt").exists())
