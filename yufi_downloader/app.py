import logging
import os
import platform
import re
import sys
import threading
import time
import traceback

import customtkinter as ctk
from PIL import Image, ImageOps
import tkinter.messagebox as tk_messagebox
from tkinter import filedialog

from . import driver_update as driver_update_module
from .constants import APP_DISPLAY_NAME, CURRENT_VERSION, HELP_TEXT, NEW_SITE_MAX_WORKERS
from .driver_update import (
    auto_check_driver_on_startup, get_local_driver_version, select_chrome_path, select_edge_path, update_driver,
)
from .epub_builder import build_epub
from .error_messages import format_user_error
from .forum import handle_forum_url
from .new_site import download_new_site_cover, fetch_chapters_concurrently, get_chapter_links
from .ui_bridge import bind_main_window, bind_status_label, show_error, update_status
from .utils import clean_filename, cleanup_epub_temp_dirs, load_config, resource_path, save_config

logger = logging.getLogger(__name__)
download_thread = None


def init_logger():
    log_dir = os.path.dirname(sys.executable) if hasattr(sys, '_MEIPASS') else os.getcwd()
    log_path = os.path.join(log_dir, "crawl_log.log")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[
            logging.FileHandler(log_path, encoding="utf-8", mode="w", delay=True),
            logging.StreamHandler()
        ]
    )


def get_output_options():
    return txt_output_var.get(), epub_output_var.get()


def persist_config():
    config["save_dir"] = save_dir
    config["username"] = entry_username.get().strip() if "entry_username" in globals() else config.get("username", "")
    config["password"] = entry_password.get().strip() if "entry_password" in globals() else config.get("password", "")
    config["selected_browser"] = browser_var.get() if "browser_var" in globals() else config.get("selected_browser", "chrome")
    config["chrome_path"] = config.get("chrome_path", chrome_path)
    config["edge_path"] = config.get("edge_path", edge_path)
    config["hide_browser"] = hide_browser_var.get() if "hide_browser_var" in globals() else config.get("hide_browser", False)
    config["skip_toc_detection"] = skip_toc_detection_var.get() if "skip_toc_detection_var" in globals() else config.get("skip_toc_detection", False)
    config["output_txt"] = txt_output_var.get() if "txt_output_var" in globals() else config.get("output_txt", True)
    config["output_epub"] = epub_output_var.get() if "epub_output_var" in globals() else config.get("output_epub", False)
    save_config(config)


def select_download_dir():
    global save_dir
    selected_dir = filedialog.askdirectory()
    if selected_dir:
        save_dir = selected_dir
        config["save_dir"] = save_dir
        label_dir.configure(text=save_dir)
        persist_config()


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


def download_novel_task(url, save_dir, username, password):
    global download_thread
    try:
        export_txt, export_epub = get_output_options()
        if "https://www.yamibo.com/novel/" in url:
            if not (chapters := get_chapter_links(url)):
                update_status("未找到章节", "red")
                show_error("未找到章节", "未能从该目录页解析到章节列表，请确认粘贴的是百合会新站小说目录页链接。")
                return
            os.makedirs(save_dir, exist_ok=True)
            total_chapters = len(chapters)
            chapter_results = fetch_chapters_concurrently(chapters, max_workers=NEW_SITE_MAX_WORKERS)
            if not chapter_results:
                update_status("章节下载失败", "red")
                show_error("下载失败", "所有章节均下载失败，请检查网络连接或稍后重试（详情见 crawl_log.log）。")
                return

            novel_text = "\n\n\n\n========================\n\n\n\n".join(item["text"].strip() for item in chapter_results if item.get("text"))
            downloaded_chapter_titles = [item["title"] for item in chapter_results]
            book_title = next((item["book_title"] for item in chapter_results if item.get("book_title")), "未命名小说")

            if export_txt:
                txt_path = os.path.join(save_dir, f"{clean_filename(book_title)}.txt")
                with open(txt_path, "w", encoding="utf-8") as f:
                    f.write(novel_text.strip())

            if export_epub:
                epub_path = os.path.join(save_dir, f"{clean_filename(book_title)}.epub")
                cover_image_path = download_new_site_cover(url, save_dir, book_title)
                build_epub(book_title, "", novel_text, epub_path, chapter_titles=downloaded_chapter_titles, cover_image_path=cover_image_path)
                cleanup_epub_temp_dirs(save_dir)
            update_status("下载完成！")
            
        elif "https://bbs.yamibo.com/thread-" in url or "https://bbs.yamibo.com/forum.php?" in url :
            
            if not username or not password:
                update_status("用户名/密码为空", "red")
                show_error("缺少账号信息", "下载百合会论坛文章需要填写用户名和密码。")
                return
            handle_forum_url(
                url,
                save_dir,
                username,
                password,
                browser_var.get(),
                config.get("chrome_path", chrome_path),
                config.get("edge_path", edge_path),
                hide_browser_var.get(),
                export_txt,
                export_epub,
                skip_toc_detection_var.get(),
            )
            
        else:
            print(url)
            update_status("不支持的URL格式", "red")
            show_error("链接格式不支持", "仅支持百合会新站目录页（www.yamibo.com/novel/...）或百合会论坛帖子链接（bbs.yamibo.com/...）。")
    except Exception as e:
        logger.error(f"下载任务异常：{e}\n{traceback.format_exc()}")
        app_dir = os.path.dirname(sys.executable) if hasattr(sys, '_MEIPASS') else os.getcwd()
        cur_browser = browser_var.get() if "browser_var" in globals() else ""
        err_title, status_short, err_dialog = format_user_error(
            e,
            browser_type=cur_browser,
            log_path=os.path.join(app_dir, "crawl_log.log"),
            stage="download",
        )
        update_status(status_short, "red")
        show_error(err_title, err_dialog)
    finally:
        root.after(0, lambda: start_btn.configure(state="normal"))
        download_thread = None

def start_download():
    global download_thread, save_dir, username, password
    url = entry_url.get().strip()
    if not url or url == "URL:":
        tk_messagebox.showerror("错误", "请输入URL")
        return
    if not save_dir:
        tk_messagebox.showerror("错误", "请选择下载位置")
        return
    export_txt, export_epub = get_output_options()
    if not export_txt and not export_epub:
        tk_messagebox.showerror("错误", "请至少选择一种输出格式：TXT 或 EPUB")
        return
    
    if download_thread and download_thread.is_alive():
        tk_messagebox.showwarning("提示", "已有下载任务在运行中！")
        return
    
    start_btn.configure(state="disabled")
    username = entry_username.get().strip()
    password = entry_password.get().strip()
    config["username"] = username
    config["password"] = password
    persist_config()  # 保存配置
    
    update_status("任务启动中...")
    download_thread = threading.Thread(target=download_novel_task, args=(url, save_dir, username, password), daemon=True)
    download_thread.start()

def check_update():
    latest = "1.1.0"
    if latest > CURRENT_VERSION:
        tk_messagebox.showinfo("更新", f"发现新版本 {latest}，当前 {CURRENT_VERSION}")
    else:
        tk_messagebox.showinfo("版本", f"当前已是最新版 {CURRENT_VERSION}")

def paste_from_clipboard():
    """清空URL输入框并粘贴剪贴板内容"""
    try:
        # 清空输入框
        entry_url.delete(0, ctk.END)
        # 获取剪贴板内容并粘贴
        clip_content = root.clipboard_get()
        entry_url.insert(0, clip_content.strip())
    except:
        # 剪贴板无内容时的提示
        tk_messagebox.showinfo("提示", "剪贴板中无可用内容")

# --- 切换浏览器路径显示 ---
def toggle_browser_path():
    """根据选中的浏览器切换显示对应的路径选择按钮"""
    browser_type = browser_var.get()
    if browser_type == "chrome":
        btn_chrome_path.grid(row=0, column=0, padx=(12, 6), pady=(10, 4), sticky="ew")
        label_chrome_path.grid(row=0, column=1, columnspan=4, padx=(0, 12), pady=(10, 4), sticky="w")
        btn_edge_path.grid_remove()
        label_edge_path.grid_remove()
    else:
        btn_edge_path.grid(row=0, column=0, padx=(12, 6), pady=(10, 4), sticky="ew")
        label_edge_path.grid(row=0, column=1, columnspan=4, padx=(0, 12), pady=(10, 4), sticky="w")
        btn_chrome_path.grid_remove()
        label_chrome_path.grid_remove()

    # 更新驱动版本显示
    label_driver_version.configure(text=f"当前{browser_type.capitalize()}Driver版本: {get_local_driver_version(browser_type)}")
    persist_config()


def show_help_info():
    """显示使用提示窗口"""
    help_window = ctk.CTkToplevel(root)
    help_window.title("使用帮助")
    help_window.geometry("540x320")
    help_window.minsize(480, 280)
    help_window.resizable(True, True)
    help_window.transient(root)
    help_window.grab_set()

    help_window.update_idletasks()
    x = (help_window.winfo_screenwidth() // 2) - (540 // 2)
    y = (help_window.winfo_screenheight() // 2) - (320 // 2)
    help_window.geometry(f"540x320+{x}+{y}")

    help_text = HELP_TEXT

    label_help = ctk.CTkLabel(
        help_window,
        text=help_text,
        font=("微软雅黑", 11),
        justify="left",
        text_color="orange",
        fg_color=help_window.cget("fg_color"),
        wraplength=500,
    )
    label_help.pack(padx=12, pady=(10, 6), fill="both", expand=True)

    btn_close = ctk.CTkButton(
        help_window,
        text="关闭",
        command=help_window.destroy,
        width=80,
        height=30,
    )
    btn_close.pack(pady=(0, 10))


# --- GUI 创建 ---
init_logger()
config = load_config()
save_dir = config.get("save_dir", "")
username = config.get("username", "")
password = config.get("password", "")
chrome_path = config.get("chrome_path", "")
edge_path = config.get("edge_path", "")

ctk.set_appearance_mode("System")
ctk.set_default_color_theme("blue")
root = ctk.CTk()
bind_main_window(root)
root.title(APP_DISPLAY_NAME)
window_width, window_height = 720, 440
root.geometry(f"{window_width}x{window_height}")
root.minsize(660, 410)
root.resizable(True, True)

# 响应式网格权重：中间行自动伸展展示背景图，左右输入区随窗口宽度拉伸
root.grid_columnconfigure(0, weight=0, minsize=108)
root.grid_columnconfigure(1, weight=3, minsize=250)
root.grid_columnconfigure(2, weight=0, minsize=12)
root.grid_columnconfigure(3, weight=0, minsize=52)
root.grid_columnconfigure(4, weight=2, minsize=185)
root.grid_rowconfigure(2, weight=1)

# 动态自适应背景图（按比例居中裁切铺满，拉伸窗口不畸变）
orig_bg_image = None
bg_img = None
bg_label = None
_bg_resize_job = None
_last_bg_size = (0, 0)

try:
    background_image_path = get_background_image_path()
    if not background_image_path:
        raise FileNotFoundError("resources folder has no background image")
    orig_bg_image = Image.open(background_image_path).convert("RGB")
    bg_img = ctk.CTkImage(
        light_image=ImageOps.fit(orig_bg_image, (window_width, window_height), method=Image.Resampling.LANCZOS),
        size=(window_width, window_height),
    )
    bg_label = ctk.CTkLabel(root, image=bg_img, text="")
    bg_label.place(x=0, y=0, relwidth=1, relheight=1)
    bg_label.lower()
except Exception:
    root.configure(fg_color="#f0f0f0")


def _apply_bg_resize(phys_w, phys_h):
    global bg_img, _last_bg_size, _bg_resize_job
    _bg_resize_job = None
    if orig_bg_image is None or bg_label is None or phys_w < 50 or phys_h < 50:
        return
    if abs(phys_w - _last_bg_size[0]) < 2 and abs(phys_h - _last_bg_size[1]) < 2:
        return
    _last_bg_size = (phys_w, phys_h)
    try:
        scaling = getattr(root, "_get_window_scaling", lambda: 1.0)() or 1.0
    except Exception:
        scaling = 1.0
    logical_w = max(1, int(round(phys_w / scaling)))
    logical_h = max(1, int(round(phys_h / scaling)))
    fitted = ImageOps.fit(orig_bg_image, (phys_w, phys_h), method=Image.Resampling.LANCZOS)
    bg_img = ctk.CTkImage(light_image=fitted, size=(logical_w, logical_h))
    bg_label.configure(image=bg_img)
    bg_label.lower()


def _on_root_configure(event):
    global _bg_resize_job
    if event.widget is not root or orig_bg_image is None:
        return
    if _bg_resize_job is not None:
        try:
            root.after_cancel(_bg_resize_job)
        except Exception:
            pass
    _bg_resize_job = root.after(40, lambda w=event.width, h=event.height: _apply_bg_resize(w, h))


root.bind("<Configure>", _on_root_configure)

# === 顶部区域：浏览器路径与驱动更新 ===
label_chrome_path = ctk.CTkLabel(
    root,
    text=f"{chrome_path if chrome_path else '默认路径'}",
    text_color="orange",
    font=("微软雅黑", 10),
    fg_color="transparent",
    anchor="w",
)
btn_chrome_path = ctk.CTkButton(
    root,
    text="选择Chrome浏览器",
    command=select_chrome_path,
    width=100,
    height=25,
    font=("微软雅黑", 10),
)

label_edge_path = ctk.CTkLabel(
    root,
    text=f"{edge_path if edge_path else '默认路径'}",
    text_color="orange",
    font=("微软雅黑", 10),
    fg_color="transparent",
    anchor="w",
)
btn_edge_path = ctk.CTkButton(
    root,
    text="选择Edge浏览器",
    command=select_edge_path,
    width=100,
    height=25,
    font=("微软雅黑", 10),
)

update_driver_btn = ctk.CTkButton(
    root,
    text="更新浏览器驱动",
    command=update_driver,
    font=("微软雅黑", 10),
    width=100,
    height=25,
)
update_driver_btn.grid(row=1, column=0, padx=(12, 6), pady=(0, 4), sticky="ew")

label_driver_version = ctk.CTkLabel(
    root,
    text=f"当前ChromeDriver版本: {get_local_driver_version('chrome')}",
    font=("微软雅黑", 10),
    fg_color="transparent",
    text_color="orange",
    anchor="w",
)
label_driver_version.grid(row=1, column=1, columnspan=4, padx=(0, 12), pady=(0, 4), sticky="w")

# === 底部控制区：第 3 行 浏览器与抓取选项 ===
browser_var = ctk.StringVar(value=config.get("selected_browser", "chrome"))
browser_frame = ctk.CTkFrame(root, fg_color="transparent")
browser_frame.grid(row=3, column=0, columnspan=2, padx=(16, 6), pady=(4, 4), sticky="w")

ctk.CTkRadioButton(
    browser_frame,
    text="Chrome",
    variable=browser_var,
    value="chrome",
    command=toggle_browser_path,
    font=("微软雅黑", 11),
).grid(row=0, column=0, padx=(0, 12))
ctk.CTkRadioButton(
    browser_frame,
    text="Edge",
    variable=browser_var,
    value="edge",
    command=toggle_browser_path,
    font=("微软雅黑", 11),
).grid(row=0, column=1)

forum_opts_frame = ctk.CTkFrame(root, fg_color="transparent")
forum_opts_frame.grid(row=3, column=3, columnspan=2, padx=(0, 16), pady=(4, 4), sticky="ew")
forum_opts_frame.grid_columnconfigure(0, weight=1)

skip_toc_detection_var = ctk.BooleanVar(value=config.get("skip_toc_detection", False))
skip_toc_detection_checkbox = ctk.CTkCheckBox(
    forum_opts_frame,
    text="不识别目录",
    variable=skip_toc_detection_var,
    command=persist_config,
    font=("微软雅黑", 11),
)
skip_toc_detection_checkbox.grid(row=0, column=0, sticky="w")

hide_browser_var = ctk.BooleanVar(value=config.get("hide_browser", False))
hide_browser_checkbox = ctk.CTkCheckBox(
    forum_opts_frame,
    text="隐藏浏览器窗口",
    variable=hide_browser_var,
    command=persist_config,
    font=("微软雅黑", 11),
)
hide_browser_checkbox.grid(row=0, column=1, padx=(8, 0), sticky="e")

# 同步驱动模块引用并初始化顶部浏览器路径显示
driver_update_module.root = root
driver_update_module.config = config
driver_update_module.browser_var = browser_var
driver_update_module.chrome_path = chrome_path
driver_update_module.edge_path = edge_path
driver_update_module.label_driver_version = label_driver_version
driver_update_module.label_chrome_path = label_chrome_path
driver_update_module.label_edge_path = label_edge_path
toggle_browser_path()

# === 底部控制区：第 4 行 URL 与用户名 ===
paste_btn = ctk.CTkButton(root, text="粘贴", command=paste_from_clipboard, width=80, height=26)
paste_btn.grid(row=4, column=0, padx=(16, 6), pady=3, sticky="ew")

entry_url = ctk.CTkEntry(root, font=("微软雅黑", 12), fg_color="transparent")
entry_url.grid(row=4, column=1, padx=(0, 4), pady=3, sticky="ew")
entry_url.insert(0, "URL:")
entry_url.bind("<FocusIn>", lambda e: entry_url.delete(0, "end") if entry_url.get() == "URL:" else None)
entry_url.bind("<FocusOut>", lambda e: entry_url.insert(0, "URL:") if not entry_url.get() else None)

ctk.CTkLabel(root, text="用户名:", font=("微软雅黑", 12), fg_color="transparent").grid(
    row=4, column=3, padx=(0, 6), pady=3, sticky="e"
)
entry_username = ctk.CTkEntry(root, font=("微软雅黑", 12), fg_color="transparent")
entry_username.insert(0, username)
entry_username.grid(row=4, column=4, padx=(0, 16), pady=3, sticky="ew")

# === 底部控制区：第 5 行 保存位置与密码 ===
ctk.CTkButton(root, text="保存位置", command=select_download_dir, width=80, height=26).grid(
    row=5, column=0, padx=(16, 6), pady=3, sticky="ew"
)
label_dir = ctk.CTkLabel(
    root,
    text=f"{save_dir if save_dir else '未选择'}",
    font=("微软雅黑", 12),
    fg_color="transparent",
    anchor="w",
)
label_dir.grid(row=5, column=1, padx=(0, 4), pady=3, sticky="ew")

ctk.CTkLabel(root, text="密码:", font=("微软雅黑", 12), fg_color="transparent").grid(
    row=5, column=3, padx=(0, 6), pady=3, sticky="e"
)
entry_password = ctk.CTkEntry(root, font=("微软雅黑", 12), show="*", fg_color="transparent")
entry_password.insert(0, password)
entry_password.grid(row=5, column=4, padx=(0, 16), pady=3, sticky="ew")

# === 底部控制区：第 6 行 开始下载、状态、导出格式与帮助 ===
start_btn = ctk.CTkButton(root, text="开始下载", command=start_download, width=80, height=26)
start_btn.grid(row=6, column=0, padx=(16, 6), pady=(4, 12), sticky="ew")

label_status = ctk.CTkLabel(
    root,
    text="下载状态: 等待开始",
    font=("微软雅黑", 12),
    text_color="green",
    fg_color="transparent",
    anchor="w",
)
label_status.grid(row=6, column=1, padx=(0, 4), pady=(4, 12), sticky="ew")
bind_status_label(label_status)

output_frame = ctk.CTkFrame(root, fg_color="transparent")
output_frame.grid(row=6, column=3, columnspan=2, padx=(0, 16), pady=(4, 12), sticky="ew")
output_frame.grid_columnconfigure(2, weight=1)

txt_output_var = ctk.BooleanVar(value=config.get("output_txt", True))
epub_output_var = ctk.BooleanVar(value=config.get("output_epub", False))
ctk.CTkCheckBox(
    output_frame,
    text="TXT",
    variable=txt_output_var,
    command=persist_config,
    font=("微软雅黑", 11),
    width=56,
).grid(row=0, column=0, padx=(0, 8), sticky="w")
ctk.CTkCheckBox(
    output_frame,
    text="EPUB",
    variable=epub_output_var,
    command=persist_config,
    font=("微软雅黑", 11),
    width=64,
).grid(row=0, column=1, padx=(0, 8), sticky="w")

btn_help = ctk.CTkButton(output_frame, text="使用帮助", command=show_help_info, width=80, height=26)
btn_help.grid(row=0, column=2, sticky="e")


def on_closing():
    persist_config()
    root.destroy()


root.protocol("WM_DELETE_WINDOW", on_closing)
root.after(600, auto_check_driver_on_startup)

root.mainloop()


