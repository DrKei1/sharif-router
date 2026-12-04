import os
import subprocess
import sys
from pathlib import Path

from app_settings import load_config


ROOT = Path(__file__).resolve().parent


def main():
    current = Path(sys.executable)
    configured = os.environ.get("PYTHON_EXE")
    console_python = Path(configured) if configured else current.with_name("python.exe")
    if console_python.name.casefold() == "pythonw.exe":
        console_python = console_python.with_name("python.exe")
    windowed_python = console_python.with_name("pythonw.exe")

    if load_config()["show_console"]:
        interpreter = console_python if console_python.is_file() else current.with_name("python.exe")
    else:
        interpreter = windowed_python if windowed_python.is_file() else current

    subprocess.Popen([str(interpreter), str(ROOT / "desktop_app.py"), *sys.argv[1:]], cwd=ROOT)


if __name__ == "__main__":
    main()
