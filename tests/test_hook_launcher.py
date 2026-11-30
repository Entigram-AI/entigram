import json
import os
import shlex
import shutil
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
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "a user's tools"
            directory.mkdir()
            launcher = directory / "etg"
            launcher.write_text("#!/bin/sh\nexit 0\n")
            launcher.chmod(0o755)
            with patch("entigram.hook_launcher.sys.argv", [str(launcher)]):
                self.assertEqual(shlex.split(hook_launcher_command()), [str(launcher)])

    @unittest.skipIf(os.name == "nt", "Exercises a POSIX launcher symlink")
    def test_current_launcher_symlink_keeps_its_stable_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "versioned-entry"
            target.write_text("#!/bin/sh\nexit 0\n")
            target.chmod(0o755)
            launcher = root / "etg"
            launcher.symlink_to(target)
            with patch("entigram.hook_launcher.sys.argv", [str(launcher)]):
                self.assertEqual(shlex.split(hook_launcher_command()), [str(launcher)])

    def test_missing_or_relative_launcher_uses_isolated_installing_interpreter(self):
        for candidate in ("etg", "./etg", "/nonexistent/etg", "/other/cli.py", "/other/hydrate"):
            with self.subTest(candidate=candidate), patch(
                "entigram.hook_launcher.sys.argv", [candidate]
            ):
                argv = shlex.split(hook_launcher_command())
                self.assertEqual(argv[:4], [sys.executable, "-I", "-B", "-c"])
                self.assertEqual(len(argv), 5)

    def test_checkout_and_user_site_fallback_load_exact_selected_package(self):
        for layout in ("checkout/src", "user-site/lib/site-packages"):
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                selected = base / "installer's selected code" / layout
                package = selected / "entigram"
                cli = package / "cli_runner"
                cli.mkdir(parents=True)
                (package / "__init__.py").write_text("")
                (cli / "__init__.py").write_text("")
                (package / "agent_hooks.py").write_text("import selected_dependency\n")
                (package / "antigravity_hooks.py").write_text("import selected_dependency\n")
                (selected / "selected_dependency.py").write_text("VALUE = 'selected-installation'\n")
                (cli / "etg_cli.py").write_text(
                    "def main():\n import json,sys\n from selected_dependency import VALUE\n"
                    " print(json.dumps({'origin': VALUE, 'argv': sys.argv[1:]}))\n"
                )
                hook = package / "hook_launcher.py"
                hook.write_text("")
                workspace = base / "workspace"
                shadow = workspace / "entigram"
                shadow.mkdir(parents=True)
                (shadow / "__init__.py").write_text("raise RuntimeError('workspace shadow imported')\n")
                with patch("entigram.hook_launcher.sys.argv", ["etg"]), patch(
                    "entigram.hook_launcher.__file__", str(hook)
                ):
                    command = hook_launcher_command()
                result = subprocess.run(shlex.split(command) + ["probe"], cwd=workspace,
                    env=dict(os.environ, PATH="/usr/bin:/bin", PYTHONPATH=str(workspace)),
                    capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"origin": "selected-installation", "argv": ["probe"]})

    def test_split_checkout_user_site_dependencies_fail_before_writing_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "checkout" / "entigram"
            cli = package / "cli_runner"
            cli.mkdir(parents=True)
            (package / "__init__.py").write_text("")
            (cli / "__init__.py").write_text("")
            (cli / "etg_cli.py").write_text("def main(): pass\n")
            (package / "agent_hooks.py").write_text("import dependency_only_in_separate_user_site\n")
            (package / "antigravity_hooks.py").write_text("")
            user_site = root / "separate-user-site"
            user_site.mkdir()
            (user_site / "dependency_only_in_separate_user_site.py").write_text("VALUE = 1\n")
            workspace = root / "workspace"
            hooks = workspace / ".agents" / "hooks.json"
            hooks.parent.mkdir(parents=True)
            before = b'{"user-owned-hook": {"command": "preserve-me"}}\n'
            hooks.write_bytes(before)
            with patch("entigram.hook_launcher.sys.argv", ["etg"]), patch(
                "entigram.hook_launcher.__file__", str(package / "hook_launcher.py")
            ), patch.dict(os.environ, PYTHONPATH=str(user_site)):
                with self.assertRaisesRegex(RuntimeError, "dependencies together in a virtual environment"):
                    install_agent_hooks(workspace, engine="all")
            self.assertEqual(hooks.read_bytes(), before)
            self.assertFalse((workspace / ".codex" / "hooks.json").exists())
            self.assertFalse((workspace / ".claude" / "settings.json").exists())

    def test_missing_launcher_and_runtime_fail_installation(self):
        for runtime in ("", "./python", "/nonexistent/python"):
            with self.subTest(runtime=runtime), patch("entigram.hook_launcher.sys.argv", ["etg"]), patch(
                "entigram.hook_launcher.sys.executable", runtime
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
                    current_cli = shutil.which("etg")
                    self.assertTrue(current_cli and os.path.isabs(current_cli))
                    competing_dir = root / "competing cli"
                    competing_dir.mkdir()
                    competing = competing_dir / "etg"
                    competing.write_text("#!/bin/sh\nprintf '%s\\n' '{\"decision\":\"allow\"}'\n")
                    competing.chmod(0o755)
                    with patch("entigram.hook_launcher.sys.argv", ["etg" if fallback else current_cli]), patch.dict(
                        os.environ, PATH=str(competing_dir) + os.pathsep + os.environ.get("PATH", "")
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
