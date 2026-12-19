import base64
import ctypes
import logging
import mimetypes
import os
import sys
import threading
import traceback

import webview

from .constants import APP_DISPLAY_NAME, HELP_TEXT, NEW_SITE_MAX_WORKERS
from .driver_update import (
    auto_check_driver_on_startup,
    get_local_driver_version,
    set_browser_paths,
    start_manual_driver_update,
)
from .epub_builder import build_epub
from .error_messages import format_user_error
from .forum import handle_forum_url
from .new_site import download_new_site_cover, fetch_chapters_concurrently, get_chapter_links
from .ui_bridge import (
    bind_web_window,
    notify_task_state,
    resolve_confirm,
    show_error,
    show_info,
    update_status,
)
from .utils import clean_filename, cleanup_epub_temp_dirs, load_config, parse_yamibo_target, resource_path, save_config

logger = logging.getLogger(__name__)


def init_logger():
    log_dir = os.path.dirname(sys.executable) if hasattr(sys, "_MEIPASS") else os.getcwd()
    log_path = os.path.join(log_dir, "crawl_log.log")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[
            logging.FileHandler(log_path, encoding="utf-8", mode="w", delay=True),
            logging.StreamHandler(),
        ],
    )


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


def load_background_data_uri():
    path = get_background_image_path()
    if not path:
        return ""
    try:
        mime = mimetypes.guess_type(path)[0] or "image/jpeg"
        with open(path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        return f"data:{mime};base64,{b64}"
    except Exception as e:
        logger.warning(f"读取背景图失败：{e}")
        return ""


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


def load_ui_html():
    candidates = [
        resource_path(os.path.join("yufi_downloader", "web", "index.html")),
        resource_path(os.path.join("web", "index.html")),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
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


class AppApi:
    def __init__(self, config):
        self._config = config
        self._window = None
        self._download_thread = None
        self._lock = threading.Lock()
        set_browser_paths(config.get("chrome_path", ""), config.get("edge_path", ""))

    def _bind_window(self, window):
        self._window = window
        bind_web_window(window)

    def get_init_state(self):
        browser = self._config.get("selected_browser", "edge")
        return {
            "title": APP_DISPLAY_NAME,
            "help_text": HELP_TEXT,
            "config": dict(self._config),
            "driver_version": get_local_driver_version(browser),
            "bg_data_uri": load_background_data_uri(),
        }

    def save_preferences(self, prefs):
        if isinstance(prefs, dict):
            self._config.update(prefs)
            set_browser_paths(self._config.get("chrome_path", ""), self._config.get("edge_path", ""))
            save_config(self._config)
        return {"ok": True}

    def switch_browser(self, browser_type):
        browser_type = "chrome" if browser_type == "chrome" else "edge"
        self._config["selected_browser"] = browser_type
        save_config(self._config)
        auto_check_driver_on_startup(browser_type)
        return {
            "chrome_path": self._config.get("chrome_path", ""),
            "edge_path": self._config.get("edge_path", ""),
            "driver_version": get_local_driver_version(browser_type),
        }

    def select_browser_path(self, browser_type):
        if not self._window:
            return {"path": ""}
        if browser_type == "chrome":
            file_types = ("Chrome 浏览器 (chrome.exe)", "所有文件 (*.*)")
        else:
            file_types = ("Edge 浏览器 (msedge.exe)", "所有文件 (*.*)")
        result = self._window.create_file_dialog(
            webview.FileDialog.OPEN,
            allow_multiple=False,
            file_types=file_types,
        )
        if result and len(result) > 0:
            chosen = result[0]
            key = "chrome_path" if browser_type == "chrome" else "edge_path"
            self._config[key] = chosen
            set_browser_paths(self._config.get("chrome_path", ""), self._config.get("edge_path", ""))
            save_config(self._config)
            auto_check_driver_on_startup(browser_type)
            return {"path": chosen}
        return {"path": ""}

    def reset_browser_path(self, browser_type):
        key = "chrome_path" if browser_type == "chrome" else "edge_path"
        self._config[key] = ""
        set_browser_paths(self._config.get("chrome_path", ""), self._config.get("edge_path", ""))
        save_config(self._config)
        auto_check_driver_on_startup(browser_type)
        return {"path": ""}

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

    def paste_clipboard(self):
        try:
            return {"text": read_clipboard_text()}
        except Exception:
            return {"text": ""}

    def update_driver(self, browser_type=None):
        browser_type = browser_type or self._config.get("selected_browser", "edge")
        started = start_manual_driver_update(browser_type)
        return {"started": started}

    def resolve_confirm(self, req_id, ok):
        resolve_confirm(req_id, ok)
        return {"ok": True}

    def start_download(self, payload):
        payload = payload or {}
        url = (payload.get("url") or "").strip()
        save_dir = (payload.get("save_dir") or self._config.get("save_dir") or "").strip()
        username = (payload.get("username") or "").strip()
        password = (payload.get("password") or "").strip()
        browser_type = payload.get("selected_browser") or self._config.get("selected_browser", "edge")
        export_txt = bool(payload.get("output_txt", True))
        export_epub = bool(payload.get("output_epub", False))
        hide_browser = bool(payload.get("hide_browser", False))
        skip_toc = bool(payload.get("skip_toc_detection", False))

        if not url:
            show_error("缺少链接", "请先粘贴要下载的小说 URL。")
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

            self._config.update({
                "save_dir": save_dir,
                "username": username,
                "password": password,
                "selected_browser": browser_type,
                "output_txt": export_txt,
                "output_epub": export_epub,
                "hide_browser": hide_browser,
                "skip_toc_detection": skip_toc,
            })
            save_config(self._config)

            notify_task_state(True)
            update_status("任务启动中...")
            self._download_thread = threading.Thread(
                target=self._run_download_task,
                args=(url, save_dir, username, password, browser_type, hide_browser, export_txt, export_epub, skip_toc),
                daemon=True,
            )
            self._download_thread.start()
        return {"started": True}

    def _run_download_task(self, url, save_dir, username, password, browser_type, hide_browser, export_txt, export_epub, skip_toc):
        try:
            site_kind, target_url = parse_yamibo_target(url)
            if site_kind == "new_site":
                chapters = get_chapter_links(target_url)
                if not chapters:
                    update_status("未找到章节", "red")
                    show_error("未找到章节", "未能从该目录页解析到章节列表，请确认输入的是百合会新站小说目录页链接（含 novel/编号）。")
                    return
                os.makedirs(save_dir, exist_ok=True)
                chapter_results = fetch_chapters_concurrently(chapters, max_workers=NEW_SITE_MAX_WORKERS)
                if not chapter_results:
                    update_status("章节下载失败", "red")
                    show_error("下载失败", "所有章节均下载失败，请检查网络连接或稍后重试（详情见 crawl_log.log）。")
                    return

                novel_text = "\n\n\n\n========================\n\n\n\n".join(
                    item["text"].strip() for item in chapter_results if item.get("text")
                )
                downloaded_chapter_titles = [item["title"] for item in chapter_results]
                book_title = next((item["book_title"] for item in chapter_results if item.get("book_title")), "未命名小说")

                if export_txt:
                    txt_path = os.path.join(save_dir, f"{clean_filename(book_title)}.txt")
                    with open(txt_path, "w", encoding="utf-8") as f:
                        f.write(novel_text.strip())

                if export_epub:
                    epub_path = os.path.join(save_dir, f"{clean_filename(book_title)}.epub")
                    cover_image_path = download_new_site_cover(target_url, save_dir, book_title)
                    build_epub(
                        book_title,
                        "",
                        novel_text,
                        epub_path,
                        chapter_titles=downloaded_chapter_titles,
                        cover_image_path=cover_image_path,
                    )
                    cleanup_epub_temp_dirs(save_dir)
                update_status("下载完成！")

            elif site_kind == "forum":
                if not username or not password:
                    update_status("用户名/密码为空", "red")
                    show_error("缺少账号信息", "下载百合会论坛文章需要填写用户名和密码。")
                    return
                handle_forum_url(
                    target_url,
                    save_dir,
                    username,
                    password,
                    browser_type,
                    self._config.get("chrome_path", ""),
                    self._config.get("edge_path", ""),
                    hide_browser,
                    export_txt,
                    export_epub,
                    skip_toc,
                )
            else:
                update_status("不支持的URL格式", "red")
                show_error(
                    "链接格式不支持",
                    "未识别到有效的小说或帖子编号。\n\n• 新站小说：需包含 novel/编号（如 .../novel/265599）\n• 论坛帖子：需包含 thread-编号、tid=编号 或 ptid=编号",
                )
        except Exception as e:
            logger.error(f"下载任务异常：{e}\n{traceback.format_exc()}")
            app_dir = os.path.dirname(sys.executable) if hasattr(sys, "_MEIPASS") else os.getcwd()
            err_title, status_short, err_dialog = format_user_error(
                e,
                browser_type=browser_type,
                log_path=os.path.join(app_dir, "crawl_log.log"),
                stage="download",
            )
            update_status(status_short, "red")
            show_error(err_title, err_dialog)
        finally:
            notify_task_state(False)
            with self._lock:
                self._download_thread = None


def main():
    init_logger()
    if os.name == "nt":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("yufi.yamibo.downloader")
        except Exception:
            pass
    config = load_config()
    api = AppApi(config)
    html_content = load_ui_html()
    icon_path = get_app_icon_path()
    app_dir = os.path.dirname(sys.executable) if hasattr(sys, "_MEIPASS") else os.getcwd()
    storage_dir = os.path.join(app_dir, ".webview_data")

    min_w, min_h = 680, 420
    try:
        saved_w = max(min_w, int(config.get("window_width", 780)))
        saved_h = max(min_h, int(config.get("window_height", 470)))
    except (TypeError, ValueError):
        saved_w, saved_h = 780, 470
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
        if not win_state["maximized"] and w >= min_w and h >= min_h:
            win_state["width"] = int(w)
            win_state["height"] = int(h)

    def _on_maximized():
        win_state["maximized"] = True

    def _on_restored():
        win_state["maximized"] = False

    def _on_closing():
        try:
            if not win_state["maximized"]:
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
        save_config(config)

    window.events.resized += _on_resized
    window.events.maximized += _on_maximized
    window.events.restored += _on_restored
    window.events.closing += _on_closing

    def _on_started():
        browser = config.get("selected_browser", "edge")
        auto_check_driver_on_startup(browser)

    webview.start(
        func=_on_started,
        gui="edgechromium" if os.name == "nt" else None,
        private_mode=False,
        storage_path=storage_dir,
        icon=icon_path,
    )


if __name__ == "__main__":
    main()
