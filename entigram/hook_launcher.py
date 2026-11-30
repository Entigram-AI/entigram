"""Installation-time launchers for hooks run outside an interactive shell."""

import os
import shlex
import sys


def hook_launcher_command() -> str:
    """Capture the CLI location rather than depending on the hook process PATH.

    Preserve the invoking CLI's stable symlink, including Homebrew's bin entry.
    Module/embedded invocations use their own Python runtime in isolated mode.
    Never select a different Core installation from the ambient PATH.
    """
    launcher = sys.argv[0] if sys.argv else ""
    if (os.path.isabs(launcher) and os.path.basename(launcher).lower() in {"etg", "etg.exe"}
            and os.path.isfile(launcher) and os.access(launcher, os.X_OK)):
        return shlex.quote(launcher)
    if (not sys.executable or not os.path.isabs(sys.executable)
            or not os.path.isfile(sys.executable) or not os.access(sys.executable, os.X_OK)):
        raise RuntimeError("Cannot install lifecycle hooks without an absolute CLI or Python runtime.")
    return shlex.join([
        sys.executable, "-I", "-B", "-m", "entigram.cli_runner.etg_cli"
    ])
