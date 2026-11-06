"""Build and verify the test-only analysis launcher, independently of releases."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import build_exe  # noqa: E402

TARGET = build_exe.Target(
    spec=ROOT / "shells" / "bestseller_analysis_fixture.spec",
    exe=ROOT / "dist" / "bestseller_analysis_fixture.exe",
    toc=ROOT / "build" / "bestseller_analysis_fixture" / "Analysis-00.toc",
)


def main() -> None:
    build_exe.build(TARGET)
    build_exe.assert_no_project_code(TARGET.toc)
    report = build_exe.verify_exe("fixture_analysis", TARGET)
    print(f"OK: {TARGET.exe}; project root: {report['project_root']}")


if __name__ == "__main__":
    main()
