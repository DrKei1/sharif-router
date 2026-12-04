@echo off
setlocal
cd /d "%~dp0"
if defined PYTHON_EXE (
    "%PYTHON_EXE%" build_windows.py %*
) else if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" build_windows.py %*
) else if exist ".venv-build\Scripts\python.exe" (
    ".venv-build\Scripts\python.exe" build_windows.py %*
) else (
    py -3.11 build_windows.py %*
)
exit /b %ERRORLEVEL%

