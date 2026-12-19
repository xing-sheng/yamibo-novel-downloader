import os
import shutil
import subprocess
import sys
from pathlib import Path

from yufi_downloader.constants import APP_DISPLAY_NAME


# ===== Build parameters =====
APP_NAME = APP_DISPLAY_NAME
PACKAGE_NAME = "yufi_downloader"
ENTRY_SCRIPT = Path(PACKAGE_NAME) / "start.py"
RESOURCE_DIR = Path(PACKAGE_NAME) / "resources"
ICON_FILE = RESOURCE_DIR / "app.ico"
WEB_DIR = Path(PACKAGE_NAME) / "web"

ONE_FILE = True
WINDOWED = True
CLEAN_BUILD = True

# Browser drivers are expected beside the final exe by the downloader.
COPY_DRIVER_FILES = True
DRIVER_FILES = ["msedgedriver.exe", "chromedriver.exe"]


def project_root():
    return Path(__file__).resolve().parent


def build_command(root):
    cmd = [sys.executable, "-m", "PyInstaller"]

    if CLEAN_BUILD:
        cmd.append("--clean")
    if ONE_FILE:
        cmd.append("--onefile")
    if WINDOWED:
        cmd.append("--windowed")

    cmd += ["--name", APP_NAME]

    icon_path = root / ICON_FILE
    if icon_path.exists():
        cmd += ["--icon", str(icon_path)]

    # Collect pywebview WebView2 runtime bindings for Windows standalone exe
    cmd += [
        "--collect-data", "webview",
        "--hidden-import", "webview.platforms.edgechromium",
        "--hidden-import", "webview.platforms.winforms",
        "--hidden-import", "clr",
    ]

    for asset_dir in (RESOURCE_DIR, WEB_DIR):
        asset_path = root / asset_dir
        if asset_path.exists():
            add_data = f"{asset_dir}{os.pathsep}{asset_dir}"
            cmd += ["--add-data", add_data]

    cmd.append(str(root / ENTRY_SCRIPT))
    return cmd


def copy_driver_files(root):
    if not COPY_DRIVER_FILES:
        return

    dist_dir = root / "dist"
    dist_dir.mkdir(exist_ok=True)
    for filename in DRIVER_FILES:
        source = root / filename
        if source.exists():
            shutil.copy2(source, dist_dir / filename)
            print(f"copied driver: {filename}")


def main():
    root = project_root()
    os.chdir(root)

    entry = root / ENTRY_SCRIPT
    if not entry.exists():
        raise FileNotFoundError(f"entry script not found: {entry}")

    cmd = build_command(root)
    print("build command:")
    print(" ".join(f'"{part}"' if " " in str(part) else str(part) for part in cmd))
    subprocess.run(cmd, check=True)
    copy_driver_files(root)

    exe_path = root / "dist" / f"{APP_NAME}.exe"
    print(f"done: {exe_path}")


if __name__ == "__main__":
    main()
