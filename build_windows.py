import argparse
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parent
RELEASE = ROOT / "dist" / "Release"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=RELEASE, help="Parent directory for the Windows package")
    output = parser.parse_args().output.resolve()
    executable = output / "GeminiWebPro" / "GeminiWebPro.exe"
    subprocess.run([sys.executable, "run_tests.py"], cwd=ROOT, check=True)
    with TemporaryDirectory(prefix="gemini-build-") as temporary:
        work = Path(temporary)
        subprocess.run(
            [
                sys.executable, "-m", "PyInstaller", "--noconfirm",
                "--distpath", str(output), "--workpath", str(work / "work"),
                "GeminiWebPro.spec",
            ],
            cwd=ROOT, check=True,
        )
        data = work / "browser-check"
        environment = os.environ | {"GEMINI_WEB_PRO_DATA_DIR": str(data)}
        result = subprocess.run(
            [str(executable), "--check-browser"], cwd=ROOT, env=environment,
            timeout=60, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode:
            log = data / "logs" / "proxy_server.log"
            details = log.read_text(encoding="utf-8") if log.is_file() else ""
            raise RuntimeError(f"Installed Edge check failed.\n{details}")
    print(f"Edge check passed. Windows release: {executable}")


if __name__ == "__main__":
    main()

