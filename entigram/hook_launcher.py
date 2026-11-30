"""Installation-time launchers for hooks run outside an interactive shell."""

import os
import shlex
import shutil
import sys


def hook_launcher_command() -> str:
    """Capture the CLI location rather than depending on the hook process PATH.

    Preserve stable launcher symlinks (including Homebrew's bin entry). When an
    installer was itself launched with a minimal PATH, use its Python runtime
    in isolated mode, without importing packages from the governed workspace.
    """
    launcher = shutil.which("etg")
    if launcher and os.path.isabs(launcher):
        return shlex.quote(launcher)
    if not sys.executable:
        raise RuntimeError("Cannot install lifecycle hooks without an absolute CLI or Python runtime.")
    return shlex.join([
        os.path.abspath(sys.executable), "-I", "-B", "-m", "entigram.cli_runner.etg_cli"
    ])
