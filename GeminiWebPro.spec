# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all


datas = [("ui", "ui")]
binaries = []
hiddenimports = [
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
]

for package in ("gemini_webapi", "curl_cffi", "playwright", "webview"):
    package_data, package_binaries, package_imports = collect_all(
        package, exclude_datas=["driver/package/.local-browsers/**"]
    )
    datas.extend(package_data)
    binaries.extend(package_binaries)
    hiddenimports.extend(package_imports)

analysis = Analysis(
    ["desktop_app.py"], binaries=binaries, datas=datas, hiddenimports=hiddenimports,
)
# Keep the Playwright driver and use the version of Edge installed on Windows.
analysis.datas = [
    item for item in analysis.datas
    if not item[0].replace(chr(92), "/").startswith("playwright/driver/package/.local-browsers/")
]
archive = PYZ(analysis.pure)
executable = EXE(
    archive, analysis.scripts, [], exclude_binaries=True, name="GeminiWebPro",
    console=False, upx=False, icon="ui/assets/app.ico",
)
release = COLLECT(
    executable, analysis.binaries, analysis.datas, name="GeminiWebPro", upx=False,
)


