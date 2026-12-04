import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def main():
    steps = (
        ("Unit and API tests", [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]),
        ("Desktop UI smoke test", [sys.executable, "tests/ui_smoke.py"]),
    )
    results = []
    for label, command in steps:
        print(f"\n=== {label} ===", flush=True)
        try:
            result = subprocess.run(command, cwd=ROOT, check=False)
            passed = result.returncode == 0
        except OSError as error:
            print(f"Could not start {label}: {error}", flush=True)
            passed = False
        results.append((label, passed))

    report = "\n".join(
        ["## Regression checks", "", "| Suite | Result |", "| --- | --- |"]
        + [f"| {label} | {'PASS' if passed else 'FAIL'} |" for label, passed in results]
    )
    print(f"\n{report}", flush=True)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(report + "\n")
    if not all(passed for _, passed in results):
        raise SystemExit(1)
    print("\nAll regression checks passed.", flush=True)


if __name__ == "__main__":
    main()
