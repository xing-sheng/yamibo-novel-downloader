import json
import os
import re
import shutil
import sys
import logging

CONFIG_FILE = "config.json"
logger = logging.getLogger(__name__)


def resource_path(relative_path):
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(os.path.abspath('.'), relative_path)


def load_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"读取配置文件失败，将使用默认配置：{e}")
    return {}


def save_config(config):
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(config, f, ensure_ascii=False, indent=2)


def clean_filename(filename):
    return re.sub(r'[\\/:*?"<>|]', '_', filename)


def cleanup_epub_temp_dirs(save_dir):
    for dirname in ("_epub_images", "_epub_covers"):
        path = os.path.join(save_dir, dirname)
        if os.path.isdir(path):
            try:
                shutil.rmtree(path)
                logger.info(f"已清理EPUB临时目录：{path}")
            except Exception as e:
                logger.warning(f"清理EPUB临时目录失败：{path} err={e}")


def find_browser_executable(browser_type, manual_path=""):
    """查找真实存在的 Chrome / Edge 可执行文件路径（手动路径 > 常见路径 > 注册表 App Paths）。"""
    browser_exe = "chrome.exe" if browser_type == "chrome" else "msedge.exe"

    if manual_path:
        expanded_manual = os.path.expandvars(manual_path.strip())
        if os.path.isfile(expanded_manual):
            return expanded_manual

    if browser_type == "chrome":
        common_paths = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
        ]
    else:
        common_paths = [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge Beta\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge Dev\Application\msedge.exe",
        ]

    for candidate in common_paths:
        expanded = os.path.expandvars(candidate)
        if os.path.isfile(expanded):
            return expanded

    if os.name == "nt":
        try:
            import winreg
            reg_subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{browser_exe}"
            for root_key in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    with winreg.OpenKey(root_key, reg_subkey) as key:
                        reg_path, _ = winreg.QueryValueEx(key, "")
                        if reg_path and os.path.isfile(reg_path):
                            return reg_path
                except OSError:
                    continue
        except Exception:
            pass

    which_hit = shutil.which(browser_exe) or shutil.which(browser_type)
    if which_hit and os.path.isfile(which_hit):
        return which_hit

    return None
