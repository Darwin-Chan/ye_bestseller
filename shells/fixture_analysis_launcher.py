"""Test-only shell; the fixture script is the only permitted child entry point."""
from __future__ import annotations

import os
import sys

from launcher_core import LauncherSpec, main as run_shell, refuse

SPEC = LauncherSpec(
    target="fixture_analysis",
    noun="销量分析测试模式",
    markers=("fixture_analyze.py", "bestseller_monitor"),
    script="fixture_analyze.py",
    log_dir=".scratch/logs/fixture-launcher",
    log_name="fixture_launcher.log",
    dialog_title="销量分析测试模式（无法启动）",
    project_modules=("bestseller_monitor", "fixture_analyze"),
)


def shell_refusal(argv: list[str]) -> str | None:
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--check":
            i += 1
        elif arg == "--check-report" and i + 1 < len(argv):
            i += 2
        elif arg.startswith("--check-report=") and arg != "--check-report=":
            i += 1
        else:
            return "测试壳只支持双击开窗或 --check；其他参数请运行 python fixture_analyze.py。"
    return None


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:]) if argv is None else list(argv)
    reason = shell_refusal(argv)
    if reason:
        return refuse(reason, env=os.environ, spec=SPEC)
    return run_shell(argv, spec=SPEC)


if __name__ == "__main__":
    sys.exit(main())
