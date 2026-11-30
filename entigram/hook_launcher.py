"""Installation-time launchers for hooks run outside an interactive shell."""

import os
import shlex
import subprocess
import sys
from pathlib import Path


def hook_launcher_command() -> str:
    """Capture the CLI location rather than depending on the hook process PATH.

    Preserve the invoking CLI's stable symlink, including Homebrew's bin entry.
    Module/embedded invocations use their own Python and exact package location.
    Never select a different Core installation from the ambient PATH.
    """
    launcher = sys.argv[0] if sys.argv else ""
    if (os.path.isabs(launcher) and os.path.basename(launcher).lower() in {"etg", "etg.exe"}
            and os.path.isfile(launcher) and os.access(launcher, os.X_OK)):
        return shlex.quote(launcher)
    if (not sys.executable or not os.path.isabs(sys.executable)
            or not os.path.isfile(sys.executable) or not os.access(sys.executable, os.X_OK)):
        raise RuntimeError("Cannot install lifecycle hooks without an absolute CLI or Python runtime.")
    package = Path(__file__).resolve().parent
    if not (package / "__init__.py").is_file() or not (package / "cli_runner" / "etg_cli.py").is_file():
        raise RuntimeError("Cannot locate the installing Core package; install Core before configuring lifecycle hooks.")
    # -I excludes cwd, PYTHONPATH and the user site. Add only the selected Core
    # installation directory, which also carries its user-site dependencies.
    # Never fall back to another package already imported by site customization.
    prefix = (
        f"import os,sys;sys.path.insert(0,{str(package.parent)!r});import entigram;"
        f"assert os.path.realpath(entigram.__file__)=={str(package / '__init__.py')!r},"
        "'Lifecycle hook resolved a different Core installation';"
    )
    # A checkout can use dependencies from a separate user site. Do not copy
    # ambient sys.path into the hook or save a launcher that cannot load its
    # real handlers. Validate imports in the exact isolated runtime first.
    try:
        subprocess.run(
            [sys.executable, "-I", "-B", "-c", prefix +
             "import entigram.agent_hooks,entigram.antigravity_hooks,entigram.cli_runner.etg_cli"],
            check=True, capture_output=True, timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(
            "Cannot load Core lifecycle hooks in the isolated Python runtime. "
            "Install Core and its dependencies together in a virtual environment, "
            "then configure hooks using that environment's absolute etg launcher. "
            "No hook configuration was written."
        ) from exc
    bootstrap = prefix + (
        "from entigram.cli_runner.etg_cli import main;sys.argv[0]='etg';sys.exit(main())"
    )
    return shlex.join([sys.executable, "-I", "-B", "-c", bootstrap])
