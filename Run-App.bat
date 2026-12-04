@echo off
setlocal
cd /d "%~dp0"
if /I "%~1"=="--server-only" goto console
if /I "%~1"=="--check-browser" goto console
if defined PYTHON_EXE (
    for %%I in ("%PYTHON_EXE%") do set "PYTHONW_EXE=%%~dpIpythonw.exe"
    if exist "%PYTHONW_EXE%" goto gui
) else if exist ".venv\Scripts\pythonw.exe" (
    set "PYTHONW_EXE=.venv\Scripts\pythonw.exe"
    goto gui
) else if exist ".venv-build\Scripts\pythonw.exe" (
    set "PYTHONW_EXE=.venv-build\Scripts\pythonw.exe"
    goto gui
) else (
    set "PYTHONW_EXE=pyw"
    goto gui
)
goto console

:gui
if "%PYTHONW_EXE%"=="pyw" (
    pyw -3.11 launch_app.pyw %*
) else (
    "%PYTHONW_EXE%" launch_app.pyw %*
)
exit /b %ERRORLEVEL%

:console
if defined PYTHON_EXE (
    "%PYTHON_EXE%" desktop_app.py %*
) else if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" desktop_app.py %*
) else if exist ".venv-build\Scripts\python.exe" (
    ".venv-build\Scripts\python.exe" desktop_app.py %*
) else (
    py -3.11 desktop_app.py %*
)
exit /b %ERRORLEVEL%

