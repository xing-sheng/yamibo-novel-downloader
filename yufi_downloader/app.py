import base64
import ctypes
import hashlib
import json
import logging
import mimetypes
import os
import sys
import threading
import traceback

import webview

from .constants import APP_DISPLAY_NAME, HELP_TEXT, NEW_SITE_MAX_WORKERS
from .embedded_browser import (
    DEFAULT_BROWSE_URL,
    FORUM_HOME_URL,
    NEW_SITE_HOME_URL,
    EmbeddedBrowserPanel,
)
from .epub_builder import build_epub
from .error_messages import format_user_error
from .forum import handle_forum_url
from .library import (
    create_folder as lib_create_folder,
    delete_books as lib_delete_books,
    delete_folder as lib_delete_folder,
    get_recorded_book_state as lib_get_recorded_book_state,
    get_recorded_signature as lib_get_recorded_signature,
    load_local_book_chapters as lib_load_local_book_chapters,
    move_books as lib_move_books,
    open_book_file as lib_open_book_file,
    record_download as lib_record_download,
    rename_folder as lib_rename_folder,
    reveal_in_explorer as lib_reveal_in_explorer,
    scan_library as lib_scan_library,
)
from .login import (
    FORUM_LOGIN_URL,
    ForumLoginRequiredError,
    activate_saved_account,
    check_forum_session,
    clear_saved_cookies,
    create_forum_session,
    deactivate_current_account,
    get_account_cookies,
    get_saved_cookie_username,
    has_auth_cookie,
    list_saved_accounts,
    remove_saved_account,
    save_cookie_dict,
)
from .new_site import (
    download_cover_from_url,
    fetch_chapters_concurrently,
    get_novel_index_info,
    update_new_site_cookies,
)
from .text_cleaner import format_novel_txt
from .ui_bridge import (
    WebViewLogHandler,
    bind_web_window,
    clear_log_history,
    get_ui_snapshot,
    notify_browser_state,
    notify_browser_url,
    notify_library_updated,
    notify_login_state,
    notify_task_state,
    resolve_confirm,
    show_error,
    show_info,
    update_status,
)
from .utils import (
    DownloadCancelledError,
    clean_filename,
    cleanup_epub_temp_dirs,
    get_data_file_path,
    load_config,
    parse_yamibo_target,
    resource_path,
    save_config,
)

logger = logging.getLogger(__name__)


def init_logger():
    log_path = get_data_file_path("crawl_log.log")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[
            logging.FileHandler(log_path, encoding="utf-8", mode="w", delay=True),
            logging.StreamHandler(),
        ],
    )
    pkg_logger = logging.getLogger("yufi_downloader")
    if not any(isinstance(h, WebViewLogHandler) for h in pkg_logger.handlers):
        wv_handler = WebViewLogHandler()
        wv_handler.setLevel(logging.INFO)
        wv_handler.setFormatter(logging.Formatter("%(message)s"))
        pkg_logger.addHandler(wv_handler)


def get_background_image_path():
    image_exts = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
    candidate_dirs = [
        resource_path(os.path.join("yufi_downloader", "resources")),
        resource_path("resources"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "resources"),
    ]
    for resources_dir in candidate_dirs:
        if not os.path.isdir(resources_dir):
            continue
        for filename in sorted(os.listdir(resources_dir)):
            path = os.path.join(resources_dir, filename)
            if os.path.isfile(path) and os.path.splitext(filename)[1].lower() in image_exts:
                return path
    return None


MAX_INLINE_BG_URI_LEN = 1_400_000
BG_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".apng", ".avif"}
BG_VIDEO_EXTS = {".mp4", ".webm"}


def validate_background_file(path):
    """校验背景文件是否有效，返回 ('image'|'video', True) 或 ('', False)。"""
    if not path or not os.path.isfile(path):
        return "", False
    ext = os.path.splitext(path)[1].lower()
    try:
        if os.path.getsize(path) <= 0:
            return "", False
    except OSError:
        return "", False

    if ext in BG_VIDEO_EXTS:
        try:
            with open(path, "rb") as f:
                head = f.read(16)
            if ext == ".mp4" and b"ftyp" in head:
                return "video", True
            if ext == ".webm" and head.startswith(b"\x1a\x45\xdf\xa3"):
                return "video", True
            logger.warning(f"背景视频文件头校验未通过：{path}")
            return "", False
        except Exception as e:
            logger.warning(f"读取背景视频失败（{path}）：{e}")
            return "", False

    if ext in BG_IMAGE_EXTS:
        if ext in (".avif", ".apng"):
            return "image", True
        try:
            from PIL import Image
            with Image.open(path) as img:
                img.verify()
            return "image", True
        except ImportError:
            return "image", True
        except Exception as e:
            logger.warning(f"背景图片校验失败（{path}）：{e}")
            return "", False

    return "", False


def _encode_image_to_data_uri(path, max_inline_bytes=1_000_000):
    kind, ok = validate_background_file(path)
    if not ok or kind != "image":
        return ""
    ext = os.path.splitext(path)[1].lower()
    try:
        from io import BytesIO
        file_size = os.path.getsize(path)
        is_animated = ext in (".gif", ".apng")
        try:
            from PIL import Image
            if ext not in (".avif", ".apng"):
                with Image.open(path) as img:
                    is_animated = is_animated or bool(getattr(img, "is_animated", False)) or (getattr(img, "n_frames", 1) > 1)
                if not is_animated and file_size > max_inline_bytes:
                    with Image.open(path) as img:
                        if img.mode not in ("RGB", "L"):
                            img = img.convert("RGB")
                        max_side = 2560
                        if max(img.size) > max_side:
                            img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                        for quality in (90, 82, 74):
                            buf = BytesIO()
                            img.save(buf, format="JPEG", quality=quality, optimize=True)
                            raw = buf.getvalue()
                            if len(raw) <= max_inline_bytes or quality == 74:
                                b64 = base64.b64encode(raw).decode("ascii")
                                return f"data:image/jpeg;base64,{b64}"
        except ImportError:
            pass

        with open(path, "rb") as f:
            raw = f.read()
        if not raw:
            return ""
        mime_override = {".apng": "image/apng", ".avif": "image/avif", ".webp": "image/webp"}
        mime = mime_override.get(ext) or mimetypes.guess_type(path)[0] or "image/jpeg"
        b64 = base64.b64encode(raw).decode("ascii")
        return f"data:{mime};base64,{b64}"
    except Exception as e:
        logger.warning(f"读取背景图失败（{path}）：{e}")
        return ""


def load_background_data_uri(custom_path=""):
    custom = (custom_path or "").strip()
    if custom:
        uri = _encode_image_to_data_uri(custom)
        if uri:
            return uri, True
        logger.warning(f"自定义背景图不可用（可能已移动、删除或损坏），自动回退到默认背景图：{custom}")

    default_path = get_background_image_path()
    if not default_path:
        return "", False
    return _encode_image_to_data_uri(default_path), False


def get_app_icon_path():
    candidates = [
        resource_path(os.path.join("yufi_downloader", "resources", "app.ico")),
        resource_path(os.path.join("resources", "app.ico")),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "resources", "app.ico"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def load_ui_html(config=None):
    candidates = [
        resource_path(os.path.join("yufi_downloader", "web", "index.html")),
        resource_path(os.path.join("web", "index.html")),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html"),
    ]
    custom_bg = (config or {}).get("custom_bg_path", "") if isinstance(config, dict) else ""
    custom_kind, custom_ok = validate_background_file(custom_bg)
    for path in candidates:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                html = f.read()
            # 有效自定义背景在启动就绪后通过 WebView2 虚拟域名原画直出（无 2MB 限制、无损支持动图与视频）；
            # 无自定义或自定义文件失效时直接内联内置默认图作为兜底。
            if custom_ok and os.name == "nt":
                html = html.replace('background-image: url("__YUFI_BG_DATA_URI__");', "")
            else:
                bg_uri, _ = load_background_data_uri(custom_bg if custom_ok and custom_kind == "image" else "")
                if bg_uri and len(bg_uri) <= MAX_INLINE_BG_URI_LEN:
                    html = html.replace("__YUFI_BG_DATA_URI__", bg_uri)
                else:
                    html = html.replace('background-image: url("__YUFI_BG_DATA_URI__");', "")
            return html
    raise FileNotFoundError("未找到前端界面文件 yufi_downloader/web/index.html")


def read_clipboard_text():
    """通过 Windows 原生剪贴板 API 读取文本，无需浏览器剪贴板权限弹窗。"""
    if os.name == "nt":
        CF_UNICODETEXT = 13
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.GetClipboardData.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        if not user32.OpenClipboard(0):
            return ""
        try:
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return ""
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr).strip()
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
    return ""


def write_clipboard_text(text):
    """通过 Windows 原生剪贴板 API 写入 Unicode 文本，不受 WebView2 非安全源限制。"""
    raw = str(text or "")
    if os.name == "nt":
        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.OpenClipboard.argtypes = [ctypes.c_void_p]
        user32.OpenClipboard.restype = ctypes.c_int
        user32.EmptyClipboard.argtypes = []
        user32.EmptyClipboard.restype = ctypes.c_int
        user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = ctypes.c_int
        kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = ctypes.c_int
        kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
        kernel32.GlobalFree.restype = ctypes.c_void_p

        data = raw.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-16-le") + b"\x00\x00"
        opened = False
        for _ in range(5):
            if user32.OpenClipboard(0):
                opened = True
                break
            import time
            time.sleep(0.02)
        if not opened:
            return False
        hmem = None
        try:
            user32.EmptyClipboard()
            hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not hmem:
                return False
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                kernel32.GlobalFree(hmem)
                return False
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                kernel32.GlobalUnlock(hmem)
            if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
                kernel32.GlobalFree(hmem)
                return False
            return True
        finally:
            user32.CloseClipboard()
    return False


class AppApi:
    def __init__(self, config):
        self._config = config
        self._window = None
        self._browser_panel = None
        self._download_thread = None
        self._lock = threading.Lock()
        self._cookie_sync_lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._pending_task = None
        self._logged_in = False
        self._logged_user = get_saved_cookie_username()
        self._browser_restored = False
        self._redirect_forum_home_after_login = False
        self._config_lock = threading.Lock()

    @staticmethod
    def _is_rememberable_url(url):
        u = (url or "").strip()
        if not u.startswith(("http://", "https://")):
            return False
        low = u.lower()
        if "action=login" in low or "action=logout" in low:
            return False
        return True

    def _remember_browser_url(self, url):
        if not self._is_rememberable_url(url):
            return
        with self._config_lock:
            if self._config.get("last_browser_url") == url:
                return
            self._config["last_browser_url"] = url
            save_config(self._config)

    def _get_saved_browser_url(self):
        saved = (self._config.get("last_browser_url") or "").strip()
        if self._is_rememberable_url(saved):
            return saved
        return DEFAULT_BROWSE_URL

    def _bind_window(self, window):
        self._window = window
        bind_web_window(window)
        self._browser_panel = EmbeddedBrowserPanel(
            window,
            on_url_change=self._on_browser_url_change,
            on_cookies_ready=self._on_browser_cookies_ready,
            on_new_site_cookies_ready=self._on_new_site_cookies_ready,
            on_state_change=self._on_browser_state_change,
        )

    def _on_browser_state_change(self, is_open, url=""):
        with self._config_lock:
            self._config["browser_was_open"] = bool(is_open)
            if self._is_rememberable_url(url):
                self._config["last_browser_url"] = url
            save_config(self._config)
        notify_browser_state(is_open, url)

    def _on_browser_url_change(self, new_url):
        if self._is_rememberable_url(new_url):
            self._remember_browser_url(new_url)
        site_kind, _ = parse_yamibo_target(new_url)
        notify_browser_url(new_url, kind=site_kind or "", downloadable=bool(site_kind))

    def _on_new_site_cookies_ready(self, cookie_map):
        if update_new_site_cookies(cookie_map):
            logger.info(f"已从内置浏览器同步新站会话 Cookie（共 {len(cookie_map)} 项）")

    def _on_browser_cookies_ready(self, cookie_map):
        if not has_auth_cookie(cookie_map):
            return
        with self._cookie_sync_lock:
            was_logged_in = self._logged_in
            save_cookie_dict(cookie_map, username="")
            if was_logged_in and self._pending_task is None:
                return
            session = create_forum_session()
            ok, logged_user = check_forum_session(session)
            if ok:
                self._logged_in = True
                self._logged_user = logged_user
                notify_login_state(True, logged_user)
                if not was_logged_in:
                    logger.info(f"内置浏览器检测到论坛登录成功：{logged_user or '已登录'}")
                    update_status(f"论坛已登录：{logged_user}" if logged_user else "论坛已登录（Cookie 已保存）")
                should_redirect_forum = self._redirect_forum_home_after_login
                self._redirect_forum_home_after_login = False
                if should_redirect_forum and self._browser_panel and self._browser_panel.is_open:
                    self._browser_panel.switch_tab("forum", url=FORUM_HOME_URL)
                pending = self._pending_task
                self._pending_task = None
                if pending:
                    self.start_download(pending)

    def _resolve_background_payload(self, custom_bg):
        custom = (custom_bg or "").strip()
        kind, ok = validate_background_file(custom)
        if ok:
            mapped_url = ""
            if self._browser_panel:
                mapped_url = self._browser_panel.map_local_background_url(custom)
            if mapped_url:
                return {
                    "ok": True,
                    "url": mapped_url,
                    "kind": kind,
                    "is_custom": True,
                    "path": custom,
                    "name": os.path.basename(custom),
                }
            if kind == "image":
                uri = _encode_image_to_data_uri(custom)
                if uri:
                    return {
                        "ok": True,
                        "url": uri,
                        "kind": "image",
                        "is_custom": True,
                        "path": custom,
                        "name": os.path.basename(custom),
                    }
        elif custom:
            logger.warning(f"自定义背景不可用（可能已移动、删除或损坏），自动回退到默认背景：{custom}")

        default_uri, _ = load_background_data_uri("")
        return {
            "ok": bool(default_uri),
            "url": default_uri,
            "kind": "image",
            "is_custom": False,
            "path": "",
            "name": "默认内置背景",
        }

    def get_init_state(self):
        snap = get_ui_snapshot()
        custom_bg = (self._config.get("custom_bg_path") or "").strip()
        bg_info = self._resolve_background_payload(custom_bg)
        return {
            "title": APP_DISPLAY_NAME,
            "help_text": HELP_TEXT,
            "config": dict(self._config),
            "logged_in": self._logged_in,
            "logged_user": self._logged_user,
            "saved_accounts": list_saved_accounts(),
            "browser_open": self._browser_panel.is_open if self._browser_panel else False,
            "bg_is_custom": bg_info["is_custom"],
            "bg_path": bg_info["path"],
            "bg_name": bg_info["name"],
            "bg_kind": bg_info["kind"],
            "bg_url": bg_info["url"] if bg_info["is_custom"] else "",
            "task_running": snap["task_running"],
            "last_status": snap["status"],
            "logs": snap["logs"],
        }

    def get_default_background(self):
        uri, _ = load_background_data_uri("")
        return {
            "ok": bool(uri),
            "url": uri,
            "kind": "image",
            "is_custom": False,
            "path": "",
            "name": "默认内置背景",
        }

    def select_background_image(self):
        if not self._window:
            return {"ok": False}
        result = self._window.create_file_dialog(
            webview.FileDialog.OPEN,
            allow_multiple=False,
            file_types=(
                "背景图片动图视频 (*.jpg;*.jpeg;*.png;*.webp;*.gif;*.apng;*.avif;*.bmp;*.mp4;*.webm)",
                "图片与动图 (*.jpg;*.jpeg;*.png;*.webp;*.gif;*.apng;*.avif;*.bmp)",
                "视频壁纸 (*.mp4;*.webm)",
                "所有文件 (*.*)",
            ),
        )
        if not result or len(result) == 0:
            return {"ok": False, "cancelled": True}
        chosen = result[0]
        kind, ok = validate_background_file(chosen)
        if not ok:
            show_error("背景文件不可用", "所选文件不是有效的图片、动图或视频（支持 JPG/PNG/GIF/WebP/APNG/AVIF/MP4/WebM），已保持当前背景不变。")
            return {"ok": False}
        payload = self._resolve_background_payload(chosen)
        if not payload.get("ok") or not payload.get("is_custom"):
            show_error("背景加载失败", "无法加载所选背景文件，已保持当前背景不变。")
            return {"ok": False}
        with self._config_lock:
            self._config["custom_bg_path"] = chosen
            save_config(self._config)
        return payload

    def reset_background_image(self):
        with self._config_lock:
            self._config["custom_bg_path"] = ""
            save_config(self._config)
        return self.get_default_background()

    def save_preferences(self, prefs):
        if isinstance(prefs, dict):
            with self._config_lock:
                self._config.update(prefs)
                save_config(self._config)
        return {"ok": True}

    def clear_logs(self):
        clear_log_history()
        return {"ok": True}

    def select_download_dir(self):
        if not self._window:
            return {"path": ""}
        result = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        if result and len(result) > 0:
            chosen = result[0]
            self._config["save_dir"] = chosen
            save_config(self._config)
            return {"path": chosen}
        return {"path": ""}

    def open_download_dir(self):
        save_dir = (self._config.get("save_dir") or "").strip()
        if not save_dir:
            show_error("未选择保存位置", "请先点击「保存位置」选择一个保存文件夹。")
            return {"ok": False}
        norm_dir = os.path.normpath(save_dir)
        if not os.path.isdir(norm_dir):
            show_error("文件夹不存在", f"当前保存位置不存在：\n{norm_dir}\n\n请重新选择有效的保存文件夹。")
            return {"ok": False}
        try:
            if os.name == "nt":
                os.startfile(norm_dir)
            else:
                import subprocess
                opener = "open" if sys.platform == "darwin" else "xdg-open"
                subprocess.Popen([opener, norm_dir])
            return {"ok": True}
        except Exception as e:
            show_error("打开文件夹失败", f"无法打开目录：{norm_dir}\n原因：{e}")
            return {"ok": False}

    def paste_clipboard(self):
        try:
            return {"text": read_clipboard_text()}
        except Exception:
            return {"text": ""}

    def copy_clipboard(self, text=""):
        try:
            ok = write_clipboard_text(text)
            return {"ok": bool(ok)}
        except Exception as e:
            logger.debug(f"写入剪贴板失败：{e}")
            return {"ok": False}

    # === 内置分屏浏览器控制 API ===
    def restore_browser_if_needed(self, dock_phys_h=0):
        if self._browser_restored or not self._browser_panel:
            return {"restored": False}
        self._browser_restored = True
        if self._config.get("browser_was_open"):
            target = self._get_saved_browser_url()
            self._browser_panel.open(target, dock_phys_h=dock_phys_h or None)
            return {"restored": True, "url": target}
        return {"restored": False}

    def toggle_browser_panel(self, dock_phys_h=0):
        if not self._browser_panel:
            return {"open": False}
        if self._browser_panel.is_open:
            self._browser_panel.close()
            return {"open": False}
        if self._browser_panel.current_url:
            self._browser_panel.open(dock_phys_h=dock_phys_h or None)
        else:
            self._browser_panel.open(self._get_saved_browser_url(), dock_phys_h=dock_phys_h or None)
        return {"open": True}

    def close_browser_panel(self):
        if self._browser_panel and self._browser_panel.is_open:
            self._browser_panel.close()
        return {"open": False}

    def set_dock_height(self, logical_height):
        if self._browser_panel:
            self._browser_panel.set_dock_height(logical_height)
        return {"ok": True}

    def browser_navigate(self, target):
        if not self._browser_panel:
            return {"ok": False}
        if target in ("new_site", "forum"):
            self._browser_panel.switch_tab(target)
        elif target == "login":
            self._browser_panel.open(FORUM_LOGIN_URL)
        else:
            self._browser_panel.open(target)
        return {"ok": True}

    def browser_back(self):
        if self._browser_panel:
            self._browser_panel.go_back()
        return {"ok": True}

    def browser_forward(self):
        if self._browser_panel:
            self._browser_panel.go_forward()
        return {"ok": True}

    def browser_reload(self):
        if self._browser_panel:
            self._browser_panel.reload()
        return {"ok": True}

    def get_saved_accounts(self):
        return {
            "accounts": list_saved_accounts(),
            "logged_in": self._logged_in,
            "logged_user": self._logged_user,
        }

    def switch_saved_account(self, username=""):
        uname = (username or "").strip()
        if not uname:
            return {"ok": False, "message": "未指定要切换的账号"}
        cookie_map = get_account_cookies(uname)
        if not cookie_map or not has_auth_cookie(cookie_map):
            remove_saved_account(uname)
            return {
                "ok": False,
                "expired": True,
                "accounts": list_saved_accounts(),
                "message": f"账号「{uname}」没有可用的登录凭证，请重新登录。",
            }

        update_status(f"正在切换到账号：{uname}...")
        session = create_forum_session(cookie_map_override=cookie_map)
        ok, verified_user = check_forum_session(session)
        if not ok:
            remove_saved_account(uname)
            if self._logged_user == uname:
                self._logged_in = False
                self._logged_user = ""
                notify_login_state(False, "")
            update_status(f"账号 {uname} 登录态已失效，请重新登录", "orange")
            if self._browser_panel:
                self._redirect_forum_home_after_login = True
                self._browser_panel.clear_forum_cookies_and_open(FORUM_LOGIN_URL)
            return {
                "ok": False,
                "expired": True,
                "accounts": list_saved_accounts(),
                "message": f"账号「{uname}」的登录态已过期，已为您打开登录页重新登录。",
            }

        final_user = verified_user or uname
        fresh_cookies = activate_saved_account(final_user) or cookie_map
        self._logged_in = True
        self._logged_user = final_user
        if self._browser_panel:
            self._browser_panel.apply_forum_cookies(fresh_cookies, reload_forum=True)
        notify_login_state(True, final_user)
        logger.info(f"已一键切换论坛账号：{final_user}")
        update_status(f"已切换到账号：{final_user}")
        return {
            "ok": True,
            "username": final_user,
            "accounts": list_saved_accounts(),
        }

    def remove_account(self, username=""):
        uname = (username or "").strip()
        if not uname:
            return {"ok": False, "accounts": list_saved_accounts()}
        was_active = self._logged_in and (self._logged_user == uname)
        remove_saved_account(uname)
        if was_active:
            self._logged_in = False
            self._logged_user = ""
            if self._browser_panel:
                self._browser_panel.clear_forum_cookies(reload_forum=True)
            notify_login_state(False, "")
            update_status(f"已移除并退出账号：{uname}")
        else:
            update_status(f"已移除账号记录：{uname}")
        return {
            "ok": True,
            "logged_in": self._logged_in,
            "logged_user": self._logged_user,
            "accounts": list_saved_accounts(),
        }

    def open_builtin_login(self, force_switch=False):
        if not self._browser_panel:
            return {"ok": False}
        self._pending_task = None
        self._redirect_forum_home_after_login = True
        if force_switch or self._logged_in:
            deactivate_current_account()
            self._logged_in = False
            self._logged_user = ""
            notify_login_state(False, "")
            self._browser_panel.clear_forum_cookies_and_open(FORUM_LOGIN_URL)
        else:
            self._browser_panel.open(FORUM_LOGIN_URL, force_reload=True)
        update_status("请在上方内置页面完成登录（登录成功后自动同步）", "orange")
        return {"ok": True}

    def open_builtin_preview(self, raw_url=""):
        if not self._browser_panel:
            return {"ok": False}
        self._redirect_forum_home_after_login = False
        raw = (raw_url or "").strip()
        if not raw:
            self._browser_panel.open(DEFAULT_BROWSE_URL)
            return {"ok": True}
        site_kind, normalized = parse_yamibo_target(raw)
        if site_kind:
            target = normalized
        elif raw.startswith(("http://", "https://")):
            target = raw
        else:
            show_error("链接格式不支持", "请输入完整链接或包含 novel/编号、thread-编号、tid=编号 的百合会链接。")
            return {"ok": False}
        self._browser_panel.open(target)
        return {"ok": True}

    def logout_forum(self):
        deactivate_current_account()
        self._logged_in = False
        self._logged_user = ""
        if self._browser_panel:
            self._browser_panel.clear_forum_cookies(reload_forum=True)
        notify_login_state(False, "")
        update_status("已退出当前论坛账号")
        return {"ok": True, "accounts": list_saved_accounts()}

    def cancel_download(self):
        with self._lock:
            if not (self._download_thread and self._download_thread.is_alive()):
                return {"cancelling": False}
            self._cancel_event.set()
        logger.warning("收到停止请求，正在中止当前下载任务...")
        update_status("正在停止下载...", "orange")
        return {"cancelling": True}

    def resolve_confirm(self, req_id, ok):
        resolve_confirm(req_id, ok)
        return {"ok": True}

    def set_library_open(self, is_open):
        if not self._browser_panel:
            return {"ok": True, "browser_suspended": False}
        if is_open:
            suspended = self._browser_panel.suspend_for_overlay()
            return {"ok": True, "browser_suspended": bool(suspended)}
        resumed = self._browser_panel.resume_after_overlay()
        return {"ok": True, "browser_resumed": bool(resumed)}

    def _get_save_dir(self):
        return (self._config.get("save_dir") or "").strip()

    def library_list(self, rel_dir="", query="", sort_by="mtime"):
        try:
            return lib_scan_library(self._get_save_dir(), rel_dir=rel_dir, query=query, sort_by=sort_by)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def library_create_folder(self, parent_rel_dir="", folder_name=""):
        try:
            return lib_create_folder(self._get_save_dir(), parent_rel_dir, folder_name)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def library_rename_folder(self, rel_dir="", new_name=""):
        try:
            return lib_rename_folder(self._get_save_dir(), rel_dir, new_name)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def library_delete_folder(self, rel_dir=""):
        try:
            return lib_delete_folder(self._get_save_dir(), rel_dir)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def library_move_books(self, rel_paths=None, target_rel_dir=""):
        try:
            return lib_move_books(self._get_save_dir(), rel_paths or [], target_rel_dir)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def library_delete_books(self, rel_paths=None):
        try:
            return lib_delete_books(self._get_save_dir(), rel_paths or [])
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def library_open_file(self, rel_path=""):
        try:
            return lib_open_book_file(self._get_save_dir(), rel_path)
        except Exception as e:
            show_error("打开失败", str(e))
            return {"ok": False, "error": str(e)}

    def library_reveal(self, rel_path=""):
        try:
            return lib_reveal_in_explorer(self._get_save_dir(), rel_path)
        except Exception as e:
            show_error("定位失败", str(e))
            return {"ok": False, "error": str(e)}

    def library_open_source(self, url=""):
        if not self._browser_panel or not url:
            return {"ok": False}
        self._redirect_forum_home_after_login = False
        self._browser_panel.open(url)
        return {"ok": True}

    def library_update_book(self, payload):
        payload = payload or {}
        url = (payload.get("source_url") or "").strip()
        rel_dir = (payload.get("rel_dir") or "").strip()
        rel_paths = payload.get("rel_paths") or []
        formats = payload.get("formats") or []
        save_dir = self._get_save_dir()

        if not url:
            show_error("缺少原链接", "这本书没有记录原始链接（可能是旧版本下载的文件），请打开原帖手动下载。")
            return {"started": False}
        if not save_dir or not os.path.isdir(save_dir):
            show_error("未选择保存位置", "请先选择有效的保存文件夹。")
            return {"started": False}

        target_dir = os.path.abspath(os.path.join(save_dir, rel_dir)) if rel_dir else os.path.abspath(save_dir)
        if os.path.commonpath([os.path.abspath(save_dir), target_dir]) != os.path.abspath(save_dir):
            show_error("路径无效", "目标目录超出保存目录范围。")
            return {"started": False}

        old_abs_paths = [
            os.path.abspath(os.path.join(save_dir, rp))
            for rp in rel_paths
            if rp
        ]
        ext_set = {str(e).lower() for e in formats}
        export_txt = ("txt" in ext_set) if ext_set else bool(self._config.get("output_txt", True))
        export_epub = ("epub" in ext_set) if ext_set else bool(self._config.get("output_epub", False))
        skip_toc = bool(self._config.get("skip_toc_detection", False))
        expected_sig = ""
        prev_sync_state = None
        prev_files = []
        if old_abs_paths and all(os.path.isfile(p) for p in old_abs_paths):
            rec_state = lib_get_recorded_book_state(target_dir, url, old_abs_paths=old_abs_paths)
            expected_sig = rec_state.get("remote_signature", "")
            prev_sync_state = rec_state.get("sync_state")
            prev_files = rec_state.get("files") or old_abs_paths

        with self._lock:
            if self._download_thread and self._download_thread.is_alive():
                show_info("提示", "已有下载任务正在运行中，请等待当前任务完成。")
                return {"started": False}

            self._cancel_event.clear()
            notify_task_state(True)
            update_status("正在检查是否有更新..." if expected_sig else "正在更新小说...")
            task_snapshot = {
                "url": url,
                "save_dir": target_dir,
                "output_txt": export_txt,
                "output_epub": export_epub,
                "skip_toc_detection": skip_toc,
                "replace_old_paths": old_abs_paths,
                "expected_signature": expected_sig,
                "prev_sync_state": prev_sync_state,
                "prev_files": prev_files,
                "book_label": (payload.get("title") or "").strip(),
            }
            self._download_thread = threading.Thread(
                target=self._run_download_task,
                args=(task_snapshot,),
                daemon=True,
            )
            self._download_thread.start()
        return {"started": True}

    def start_download(self, payload):
        payload = payload or {}
        url = (payload.get("url") or "").strip()
        save_dir = (payload.get("save_dir") or self._config.get("save_dir") or "").strip()
        export_txt = bool(payload.get("output_txt", True))
        export_epub = bool(payload.get("output_epub", False))
        skip_toc = bool(payload.get("skip_toc_detection", False))

        if not url:
            show_error("缺少链接", "请先粘贴小说链接，或点击「打开百合会」打开想下载的小说/帖子页面。")
            return {"started": False}
        if not save_dir:
            show_error("未选择保存位置", "请先点击「保存位置」选择一个保存文件夹。")
            return {"started": False}
        if not export_txt and not export_epub:
            show_error("未选择格式", "请至少选择一种导出格式（TXT 或 EPUB）。")
            return {"started": False}

        with self._lock:
            if self._download_thread and self._download_thread.is_alive():
                show_info("提示", "已有下载任务正在运行中，请等待当前任务完成。")
                return {"started": False}

            with self._config_lock:
                self._config.update({
                    "draft_url": url,
                    "save_dir": save_dir,
                    "output_txt": export_txt,
                    "output_epub": export_epub,
                    "skip_toc_detection": skip_toc,
                })
                save_config(self._config)

            self._cancel_event.clear()
            notify_task_state(True)
            update_status("任务启动中...")
            task_snapshot = {
                "url": url,
                "save_dir": save_dir,
                "output_txt": export_txt,
                "output_epub": export_epub,
                "skip_toc_detection": skip_toc,
            }
            self._download_thread = threading.Thread(
                target=self._run_download_task,
                args=(task_snapshot,),
                daemon=True,
            )
            self._download_thread.start()
        return {"started": True}

    def _run_download_task(self, task):
        url = task["url"]
        save_dir = task["save_dir"]
        export_txt = task["output_txt"]
        export_epub = task["output_epub"]
        skip_toc = task["skip_toc_detection"]
        replace_old_paths = task.get("replace_old_paths")
        expected_signature = (task.get("expected_signature") or "").strip()
        prev_sync_state = task.get("prev_sync_state")
        prev_files = task.get("prev_files") or []
        book_label = (task.get("book_label") or "").strip()
        need_builtin_login = False

        try:
            site_kind, target_url = parse_yamibo_target(url)
            if site_kind == "new_site":
                if self._browser_panel:
                    self._browser_panel.sync_new_site_cookies(wait_timeout=0.5)
                index_info = get_novel_index_info(target_url, cancel_event=self._cancel_event)
                chapters = index_info["chapters"]
                if not chapters:
                    update_status("未找到章节", "red")
                    show_error("未找到章节", "未能从该目录页解析到章节列表，请确认输入的是百合会新站小说目录页链接（含 novel/编号）。")
                    return
                new_site_sig = hashlib.sha1(
                    json.dumps(
                        [[c.get("url", ""), c.get("title", "")] for c in chapters],
                        ensure_ascii=False,
                    ).encode("utf-8")
                ).hexdigest()
                if expected_signature and new_site_sig == expected_signature:
                    name_hint = f"《{book_label or index_info.get('book_title', '')}》" if (book_label or index_info.get("book_title")) else "该小说"
                    logger.info(f"检查更新：{name_hint}章节无变化（共 {len(chapters)} 章），跳过下载")
                    update_status(f"{name_hint}已是最新（共 {len(chapters)} 章），无需更新")
                    return

                os.makedirs(save_dir, exist_ok=True)
                old_by_url = {}
                reused_cover_path = None
                if isinstance(prev_sync_state, dict) and prev_sync_state.get("mode") == "new_site" and prev_files:
                    old_keys = prev_sync_state.get("chapter_keys") or []
                    if old_keys:
                        old_chaps, old_cov = lib_load_local_book_chapters(
                            prev_files,
                            len(old_keys),
                            os.path.join(save_dir, "_epub_reuse"),
                            need_epub_assets=export_epub,
                        )
                        if old_chaps and len(old_chaps) == len(old_keys):
                            cand_map = {str(k): ch for k, ch in zip(old_keys, old_chaps)}
                            if any(c["url"] in cand_map for c in chapters):
                                old_by_url = cand_map
                                reused_cover_path = old_cov

                reused_count = 0
                if old_by_url:
                    missing_chapters = [c for c in chapters if c["url"] not in old_by_url]
                    reused_count = len(chapters) - len(missing_chapters)
                    logger.info(
                        f"新站启用增量更新：复用本地 {reused_count}/{len(chapters)} 章，仅需抓取新增/缺失 {len(missing_chapters)} 章"
                    )
                    if missing_chapters:
                        update_status(f"增量更新：已复用 {reused_count} 章，抓取新增 {len(missing_chapters)} 章...")
                        fetched_results, failed_chapters = fetch_chapters_concurrently(
                            missing_chapters,
                            max_workers=NEW_SITE_MAX_WORKERS,
                            cancel_event=self._cancel_event,
                            referer_url=target_url,
                        )
                    else:
                        fetched_results, failed_chapters = [], []

                    fetched_by_url = {item["url"]: item for item in fetched_results if item.get("url")}
                    chapter_results = []
                    for idx, ch in enumerate(chapters):
                        c_url = ch["url"]
                        if c_url in old_by_url:
                            old_ch = old_by_url[c_url]
                            chapter_results.append({
                                "index": idx,
                                "url": c_url,
                                "title": old_ch.get("title") or ch.get("title") or f"章节{idx + 1}",
                                "book_title": "",
                                "body": old_ch.get("body") or "",
                                "images": list(old_ch.get("images") or []),
                            })
                        elif c_url in fetched_by_url:
                            new_ch = fetched_by_url[c_url]
                            new_ch["index"] = idx
                            chapter_results.append(new_ch)
                else:
                    chapter_results, failed_chapters = fetch_chapters_concurrently(
                        chapters,
                        max_workers=NEW_SITE_MAX_WORKERS,
                        cancel_event=self._cancel_event,
                        referer_url=target_url,
                    )

                if not chapter_results:
                    cleanup_epub_temp_dirs(save_dir)
                    update_status("章节下载失败", "red")
                    show_error("下载失败", "所有章节均下载失败，请检查网络连接或稍后重试（详情见 crawl_log.log）。")
                    return

                book_title = (
                    index_info.get("book_title")
                    or next((item["book_title"] for item in chapter_results if item.get("book_title")), "")
                    or "未命名小说"
                )
                author = index_info.get("author") or ""
                saved_files = []

                if export_txt:
                    txt_path = os.path.join(save_dir, f"{clean_filename(book_title)}.txt")
                    with open(txt_path, "w", encoding="utf-8") as f:
                        f.write(format_novel_txt(book_title, author, chapter_results))
                    saved_files.append(txt_path)

                if export_epub:
                    epub_path = os.path.join(save_dir, f"{clean_filename(book_title)}.epub")
                    if reused_cover_path and os.path.isfile(reused_cover_path):
                        cover_image_path = reused_cover_path
                        logger.info("新站增量更新：已直接复用本地旧 EPUB 封面")
                    else:
                        cover_image_path = download_cover_from_url(
                            index_info.get("cover_url", ""),
                            target_url,
                            save_dir,
                            book_title,
                            cancel_event=self._cancel_event,
                        )
                    build_epub(
                        book_title,
                        author,
                        output_path=epub_path,
                        chapters=chapter_results,
                        cover_image_path=cover_image_path,
                    )
                    saved_files.append(epub_path)
                cleanup_epub_temp_dirs(save_dir)

                new_sync_state = {
                    "mode": "new_site",
                    "chapter_keys": [item.get("url", "") for item in chapter_results if item.get("url")],
                }
                lib_record_download(
                    target_dir=save_dir,
                    source_url=target_url,
                    site_kind="new_site",
                    title=book_title,
                    author=author,
                    saved_paths=saved_files,
                    chapter_count=len(chapter_results),
                    replace_old_paths=replace_old_paths,
                    remote_signature=new_site_sig if not failed_chapters else "",
                    sync_state=new_sync_state,
                )
                notify_library_updated()
                if failed_chapters:
                    failed_names = "、".join(f"第{fc['index']}章({fc['title']})" for fc in failed_chapters[:5])
                    if len(failed_chapters) > 5:
                        failed_names += f" 等共 {len(failed_chapters)} 章"
                    logger.warning(f"新站部分章节抓取失败：{failed_names}")
                    update_status(f"下载完成（{len(failed_chapters)} 章失败，详见日志）", "orange")
                    show_info(
                        "部分章节抓取失败",
                        f"已保存成功抓取的 {len(chapter_results)}/{len(chapters)} 章。\n\n以下章节重试 3 次后仍失败：\n{failed_names}\n\n可稍后在书库点击「更新」自动只补全缺失章节。",
                    )
                elif reused_count > 0:
                    added_n = max(0, len(chapter_results) - reused_count)
                    logger.info(f"新站增量更新成功：复用 {reused_count} 章、新增 {added_n} 章")
                    update_status(f"增量更新完成（复用 {reused_count} 章 / 新增 {added_n} 章）")
                else:
                    update_status("下载完成！")

            elif site_kind == "forum":
                try:
                    forum_res = handle_forum_url(
                        target_url,
                        save_dir,
                        export_txt,
                        export_epub,
                        skip_toc,
                        cancel_event=self._cancel_event,
                        expected_signature=expected_signature,
                        prev_sync_state=prev_sync_state,
                        prev_files=prev_files,
                    )
                    if isinstance(forum_res, dict) and not forum_res.get("up_to_date") and forum_res.get("saved_files"):
                        lib_record_download(
                            target_dir=save_dir,
                            source_url=target_url,
                            site_kind="forum",
                            title=forum_res.get("title", ""),
                            author=forum_res.get("author", ""),
                            saved_paths=forum_res.get("saved_files"),
                            chapter_count=forum_res.get("chapter_count"),
                            replace_old_paths=replace_old_paths,
                            remote_signature=forum_res.get("remote_signature", ""),
                            sync_state=forum_res.get("sync_state"),
                        )
                        notify_library_updated()
                except ForumLoginRequiredError as login_err:
                    logger.info(f"需要内置网页登录：{login_err}")
                    need_builtin_login = True
            else:
                update_status("不支持的URL格式", "red")
                show_error(
                    "链接格式不支持",
                    "未识别到有效的小说或帖子编号。\n\n• 新站小说：需包含 novel/编号（如 .../novel/265599）\n• 论坛帖子：需包含 thread-编号、tid=编号 或 ptid=编号",
                )
        except DownloadCancelledError:
            cleanup_epub_temp_dirs(save_dir)
            logger.warning("下载任务已手动停止。")
            update_status("已停止下载", "orange")
        except Exception as e:
            logger.error(f"下载任务异常：{e}\n{traceback.format_exc()}")
            err_title, status_short, err_dialog = format_user_error(
                e,
                log_path=get_data_file_path("crawl_log.log"),
                stage="download",
            )
            update_status(status_short, "red")
            show_error(err_title, err_dialog)
        finally:
            notify_task_state(False)
            with self._lock:
                self._download_thread = None

        if need_builtin_login and self._browser_panel:
            self._pending_task = task
            self._redirect_forum_home_after_login = True
            self._browser_panel.open(FORUM_LOGIN_URL)
            update_status("请在上方内置页面登录百合会，登录后将自动继续下载", "orange")


def main():
    init_logger()
    if os.name == "nt":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("yufi.yamibo.downloader")
        except Exception:
            pass
    config = load_config()
    html_content = load_ui_html(config)
    api = AppApi(config)
    icon_path = get_app_icon_path()
    storage_dir = get_data_file_path("webview_data")

    min_w, min_h = 620, 400
    default_w, default_h = 1040, 640
    try:
        saved_w = max(min_w, int(config.get("window_width", default_w)))
        saved_h = max(min_h, int(config.get("window_height", default_h)))
    except (TypeError, ValueError):
        saved_w, saved_h = default_w, default_h
    saved_maximized = bool(config.get("window_maximized", False))

    win_state = {
        "width": saved_w,
        "height": saved_h,
        "maximized": saved_maximized,
    }

    window = webview.create_window(
        APP_DISPLAY_NAME,
        html=html_content,
        js_api=api,
        width=saved_w,
        height=saved_h,
        min_size=(min_w, min_h),
        resizable=True,
        maximized=saved_maximized,
        background_color="#141824",
    )
    api._bind_window(window)

    def _on_resized(w, h):
        if (
            not win_state["maximized"]
            and not (api._browser_panel and api._browser_panel.is_open)
            and w >= min_w
            and h >= min_h
        ):
            win_state["width"] = int(w)
            win_state["height"] = int(h)

    def _on_maximized():
        win_state["maximized"] = True

    def _on_restored():
        win_state["maximized"] = False

    def _on_closing():
        try:
            if not win_state["maximized"] and not (api._browser_panel and api._browser_panel.is_open):
                cur_w = int(window.width)
                cur_h = int(window.height)
                if cur_w >= min_w and cur_h >= min_h:
                    win_state["width"] = cur_w
                    win_state["height"] = cur_h
        except Exception:
            pass
        config["window_width"] = win_state["width"]
        config["window_height"] = win_state["height"]
        config["window_maximized"] = win_state["maximized"]
        if api._browser_panel:
            config["browser_was_open"] = bool(api._browser_panel.is_open)
            cur_url = api._browser_panel.current_url
            if api._is_rememberable_url(cur_url):
                config["last_browser_url"] = cur_url
        save_config(config)

    window.events.resized += _on_resized
    window.events.maximized += _on_maximized
    window.events.restored += _on_restored
    window.events.closing += _on_closing

    def _on_started():
        def _check_cookie():
            session = create_forum_session()
            ok, logged_user = check_forum_session(session)
            api._logged_in = ok
            api._logged_user = logged_user if ok else ""
            notify_login_state(ok, api._logged_user)
            if api._browser_panel:
                api._browser_panel.sync_new_site_cookies(wait_timeout=0)

        threading.Thread(target=_check_cookie, daemon=True).start()

    webview.start(
        func=_on_started,
        gui="edgechromium" if os.name == "nt" else None,
        private_mode=False,
        storage_path=storage_dir,
        icon=icon_path,
    )


if __name__ == "__main__":
    main()
