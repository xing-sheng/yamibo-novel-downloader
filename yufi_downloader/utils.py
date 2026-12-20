import json
import os
import re
import shutil
import sys
import logging

CONFIG_FILE = "config.json"
DATA_DIR_NAME = "downloader_data"
logger = logging.getLogger(__name__)
_legacy_migrated = False


def get_app_dir():
    return os.path.dirname(sys.executable) if hasattr(sys, "_MEIPASS") else os.getcwd()


def _migrate_legacy_data_files(app_dir, data_dir):
    """兼容升级：自动把旧版散落在程序根目录的数据文件/缓存无感迁入 downloader_data/。"""
    legacy_pairs = (
        ("config.json", "config.json"),
        ("forum_cookies.json", "forum_cookies.json"),
        ("library.json", "library.json"),
        ("crawl_log.log", "crawl_log.log"),
        (".webview_data", "webview_data"),
    )
    for old_name, new_name in legacy_pairs:
        src = os.path.join(app_dir, old_name)
        dst = os.path.join(data_dir, new_name)
        if os.path.exists(src) and not os.path.exists(dst):
            try:
                shutil.move(src, dst)
            except Exception as e:
                logger.warning(f"迁移旧版数据 {old_name} 失败（已忽略）：{e}")


def get_data_dir():
    global _legacy_migrated
    app_dir = get_app_dir()
    data_dir = os.path.join(app_dir, DATA_DIR_NAME)
    os.makedirs(data_dir, exist_ok=True)
    if not _legacy_migrated:
        _legacy_migrated = True
        _migrate_legacy_data_files(app_dir, data_dir)
    return data_dir


def get_data_file_path(filename):
    return os.path.join(get_data_dir(), filename)


class DownloadCancelledError(Exception):
    """用户手动取消下载任务时抛出的控制异常。"""


def check_cancelled(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelledError("用户取消了下载")


def resource_path(relative_path):
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(os.path.abspath('.'), relative_path)


def _get_config_path():
    return get_data_file_path(CONFIG_FILE)


def load_config():
    cfg_path = _get_config_path()
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                if isinstance(data, dict):
                    # 自动清理历史遗留的明文账号/密码字段，提升本地安全性
                    removed = False
                    for secret_key in ("username", "password"):
                        if secret_key in data:
                            data.pop(secret_key, None)
                            removed = True
                    if removed:
                        save_config(data)
                    return data
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"读取配置文件失败，将使用默认配置：{e}")
    return {}


def save_config(config):
    clean = {k: v for k, v in (config or {}).items() if k not in ("username", "password")}
    with open(_get_config_path(), 'w', encoding='utf-8') as f:
        json.dump(clean, f, ensure_ascii=False, indent=2)


def clean_filename(filename):
    return re.sub(r'[\\/:*?"<>|]', '_', filename)


def cleanup_epub_temp_dirs(save_dir):
    for dirname in ("_epub_images", "_epub_covers", "_epub_reuse"):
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


def parse_yamibo_target(raw_input):
    """解析并归一化百合会新站/论坛链接，返回 (site_kind, normalized_url)。

    site_kind 为 "new_site"、"forum" 或 None。
    只要包含对应编号模式（新站 novel/编号；论坛 thread-编号 / tid=编号 / ptid=编号）即可识别，
    自动兼容 http/https、任意页码、额外参数及短格式。
    """
    text = (raw_input or "").strip()
    if not text:
        return None, ""

    # 1. 新站目录页：含 novel/<数字>
    novel_match = re.search(r"(?:^|/)novel/(\d+)(?:[/?#]|$)", text, flags=re.IGNORECASE)
    if novel_match:
        novel_id = novel_match.group(1)
        return "new_site", f"https://www.yamibo.com/novel/{novel_id}"

    # 2. 论坛帖子：含 thread-<数字> 或 tid=<数字> / ptid=<数字>
    tid = None
    tid_match = re.search(r"(?:^|[?&#])p?tid=(\d+)\b", text, flags=re.IGNORECASE)
    if tid_match:
        tid = tid_match.group(1)
    else:
        thread_match = re.search(r"thread-(\d+)(?:-\d+-\d+\.html|\b)", text, flags=re.IGNORECASE)
        if thread_match:
            tid = thread_match.group(1)

    if tid:
        authorid_match = re.search(r"(?:^|[?&#])authorid=(\d+)\b", text, flags=re.IGNORECASE)
        if authorid_match:
            return "forum", f"https://bbs.yamibo.com/forum.php?mod=viewthread&tid={tid}&authorid={authorid_match.group(1)}"
        return "forum", f"https://bbs.yamibo.com/forum.php?mod=viewthread&tid={tid}"

    return None, text
