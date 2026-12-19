import logging
import os
import platform
import re
import sys
import threading
import time
import traceback

import customtkinter as ctk
from PIL import Image
import tkinter.messagebox as tk_messagebox
from tkinter import filedialog

from . import driver_update as driver_update_module
from .constants import APP_DISPLAY_NAME, CURRENT_VERSION, HELP_TEXT, NEW_SITE_MAX_WORKERS
from .driver_update import (
    get_local_driver_version, select_chrome_path, select_edge_path, update_driver,
)
from .epub_builder import build_epub
from .forum import handle_forum_url
from .new_site import download_new_site_cover, fetch_chapters_concurrently, get_chapter_links
from .ui_bridge import bind_main_window, bind_status_label, update_status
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
                tk_messagebox.showerror("错误", "未找到章节")
                return
            os.makedirs(save_dir, exist_ok=True)
            total_chapters = len(chapters)
            chapter_results = fetch_chapters_concurrently(chapters, max_workers=NEW_SITE_MAX_WORKERS)
            if not chapter_results:
                update_status("章节下载失败", "red")
                tk_messagebox.showerror("错误", "没有成功下载任何章节")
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
                tk_messagebox.showerror("错误", "百合会论坛爬取需要填写用户名和密码！")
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
            tk_messagebox.showerror("错误", "不支持的URL格式")
    except Exception as e:
        update_status(f"任务异常: {e}", "red")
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
        # 显示Chrome路径选择按钮和标签
        btn_chrome_path.place(x=10, y=5)
        label_chrome_path.place(x=115, y=5)
        # 隐藏Edge相关控件
        btn_edge_path.place_forget()
        label_edge_path.place_forget()
    else:
        # 显示Edge路径选择按钮和标签
        btn_edge_path.place(x=10, y=5)
        label_edge_path.place(x=115, y=5)
        # 隐藏Chrome相关控件
        btn_chrome_path.place_forget()
        label_chrome_path.place_forget()
    
    # 更新驱动版本显示
    label_driver_version.configure(text=f"当前{browser_type.capitalize()}Driver版本: {get_local_driver_version(browser_type)}")
    persist_config()


def show_help_info():
    """显示使用提示窗口"""
    # 创建提示窗口
    help_window = ctk.CTkToplevel(root)
    help_window.title("使用帮助")
    # 统一窗口尺寸（直接设为500x300，避免重复覆盖）
    help_window.geometry("500x300")  
    help_window.resizable(False, False)
    help_window.transient(root)
    help_window.grab_set()
    
    # 窗口居中（基于最终尺寸计算）
    help_window.update_idletasks()
    x = (help_window.winfo_screenwidth() // 2) - (500 // 2)
    y = (help_window.winfo_screenheight() // 2) - (300 // 2)
    help_window.geometry(f"500x300+{x}+{y}")
    
    help_text = HELP_TEXT
    
    # 标签设置：填充整个窗口 + 匹配窗口背景
    label_help = ctk.CTkLabel(
        help_window,
        text=help_text,
        font=("微软雅黑", 11),
        justify="left",
        text_color="orange",
        fg_color=help_window.cget("fg_color"),  # 标签背景色与窗口一致
        wraplength=480  # 文本自动换行（避免超出窗口）
    )
    # 用pack铺满窗口（padx/pady留边距）
    label_help.pack(padx=0, pady=0, fill="both", expand=True)
    
    # 关闭按钮（底部居中）
    btn_close = ctk.CTkButton(
        help_window,
        text="关闭",
        command=help_window.destroy,
        width=80,
        height=30
    )
    btn_close.pack(pady=0)


# --- GUI 创建 ---
init_logger()
config = load_config()
save_dir = config.get("save_dir", "")
username = config.get("username", "")
password = config.get("password", "")
# 初始化浏览器路径变量
chrome_path = config.get("chrome_path", "")
edge_path = config.get("edge_path", "")

ctk.set_appearance_mode("System")
ctk.set_default_color_theme("blue")
root = ctk.CTk()
bind_main_window(root)
root.title(APP_DISPLAY_NAME)
window_width, window_height = 658, 400  # 调整窗口高度
root.geometry(f"{window_width}x{window_height}")
root.resizable(False, False)

try:
    background_image_path = get_background_image_path()
    if not background_image_path:
        raise FileNotFoundError("resources folder has no background image")
    bg_img = ctk.CTkImage(light_image=Image.open(background_image_path).resize((window_width, window_height), Image.Resampling.LANCZOS), size=(window_width, window_height))
    ctk.CTkLabel(root, image=bg_img, text="").pack()
except:
    root.configure(fg_color="#f0f0f0")

# 浏览器选择框
browser_var = ctk.StringVar(value=config.get("selected_browser", "chrome"))
print(config.get("selected_browser", "chrome"))
browser_frame = ctk.CTkFrame(root, fg_color="transparent")
browser_frame.place(x=20, y=283)

ctk.CTkRadioButton(browser_frame, text="Chrome", variable=browser_var, value="chrome", 
                  command=toggle_browser_path, font=("微软雅黑", 11)).grid(row=0, column=0, padx=1)
ctk.CTkRadioButton(browser_frame, text="Edge", variable=browser_var, value="edge", 
                  command=toggle_browser_path, font=("微软雅黑", 11)).grid(row=0, column=1, padx=1)

output_frame = ctk.CTkFrame(root, fg_color="transparent")
output_frame.place(x=380, y=371)
txt_output_var = ctk.BooleanVar(value=config.get("output_txt", True))
epub_output_var = ctk.BooleanVar(value=config.get("output_epub", False))
ctk.CTkCheckBox(output_frame, text="TXT", variable=txt_output_var, command=persist_config, font=("微软雅黑", 10)).grid(row=0, column=0, padx=1)
ctk.CTkCheckBox(output_frame, text="EPUB", variable=epub_output_var, command=persist_config, font=("微软雅黑", 10)).grid(row=0, column=1, padx=1)

# 隐藏浏览器窗口的勾选框
hide_browser_var = ctk.BooleanVar(value=config.get("hide_browser", False))
hide_browser_checkbox = ctk.CTkCheckBox(
    root,
    text="隐藏浏览器窗口",
    variable=hide_browser_var,
    command=persist_config,
    font=("微软雅黑", 11)
)
hide_browser_checkbox.place(x=530, y=281)

# 跳过目录识别，直接按作者全部帖子提取
skip_toc_detection_var = ctk.BooleanVar(value=config.get("skip_toc_detection", False))
skip_toc_detection_checkbox = ctk.CTkCheckBox(
    root,
    text="不识别目录",
    variable=skip_toc_detection_var,
    command=persist_config,
    font=("微软雅黑", 11)
)
skip_toc_detection_checkbox.place(x=380, y=281)


# 更新驱动按钮
update_driver_btn = ctk.CTkButton(root, text="更新浏览器驱动", command=update_driver,font=("微软雅黑", 10),width=100, height=25)
update_driver_btn.place(x=10, y=33)

# 驱动版本显示
label_driver_version = ctk.CTkLabel(root, text=f"当前ChromeDriver版本: {get_local_driver_version('chrome')}", 
                                  font=("微软雅黑", 10), fg_color="transparent",text_color="orange")
label_driver_version.place(x=115, y=30)

# Chrome路径选择控件
label_chrome_path = ctk.CTkLabel(
    root, 
    text=f"{chrome_path if chrome_path else '默认路径'}", 
    text_color="orange", 
    font=("微软雅黑", 10), 
    fg_color="transparent"
)
btn_chrome_path = ctk.CTkButton(
    root, 
    text="选择Chrome浏览器", 
    command=select_chrome_path, 
    width=80, 
    height=25,
    font=("微软雅黑", 10)
)

# Edge路径选择控件
label_edge_path = ctk.CTkLabel(
    root, 
    text=f"{edge_path if edge_path else '默认路径'}", 
    text_color="orange", 
    font=("微软雅黑", 10), 
    fg_color="transparent"
)
btn_edge_path = ctk.CTkButton(
    root, 
    text="选择Edge浏览器", 
    command=select_edge_path, 
    width=100, 
    height=25,
    font=("微软雅黑", 10)
)

# 初始显示选中的浏览器路径框
driver_update_module.root = root
driver_update_module.config = config
driver_update_module.browser_var = browser_var
driver_update_module.chrome_path = chrome_path
driver_update_module.edge_path = edge_path
driver_update_module.label_driver_version = label_driver_version
driver_update_module.label_chrome_path = label_chrome_path
driver_update_module.label_edge_path = label_edge_path
toggle_browser_path()

# # 提示信息
# ctk.CTkLabel(root, text="若无法启动浏览器请尝试更新驱动", font=("微软雅黑", 10), text_color="orange", fg_color="transparent").place(x=10, y=60)
# ctk.CTkLabel(root, text="若默认路径无效请指定浏览器exe位置", font=("微软雅黑", 10), text_color="orange", fg_color="transparent").place(x=10, y=80)

# URL输入框
entry_url = ctk.CTkEntry(root, width=310, font=("微软雅黑", 12), fg_color="transparent")
entry_url.place(x=65, y=312)
entry_url.insert(0, "URL:")
entry_url.bind("<FocusIn>", lambda e: entry_url.delete(0, "end") if entry_url.get() == "URL:" else None)
entry_url.bind("<FocusOut>", lambda e: entry_url.insert(0, "URL:") if not entry_url.get() else None)

# 粘贴按钮
paste_btn = ctk.CTkButton(root, text="粘贴", command=paste_from_clipboard, width=30, height=20)
paste_btn.place(x=20, y=315)

# 下载路径选择
ctk.CTkButton(root, text="保存位置", command=select_download_dir,width=60, height=25).place(x=20, y=342)
label_dir = ctk.CTkLabel(root, text=f"{save_dir if save_dir else '未选择'}", 
                       font=("微软雅黑", 12), fg_color="transparent")
label_dir.place(x=90, y=342)
label_dir.lift()

# 用户名密码
# ctk.CTkLabel(root, text="百合会论坛文章才需要用户名和密码", font=("微软雅黑", 10), text_color="orange", fg_color="transparent").place(x=380, y=371)

# 用户名密码
ctk.CTkLabel(root, text="用户名:", font=("微软雅黑", 12),  fg_color="transparent").place(x=380, y=312)
entry_username = ctk.CTkEntry(root, width=200, font=("微软雅黑", 12), fg_color="transparent")
entry_username.insert(0, username)
entry_username.place(x=440, y=312)

ctk.CTkLabel(root, text="密码:", font=("微软雅黑", 12),  fg_color="transparent").place(x=380, y=342)
entry_password = ctk.CTkEntry(root, width=200, font=("微软雅黑", 12), show="*", fg_color="transparent")
entry_password.insert(0, password)
entry_password.place(x=440, y=342)



# 开始下载按钮
start_btn = ctk.CTkButton(root, text="开始下载", command=start_download, width=60, height=25)
start_btn.place(x=20, y=373)
label_status = ctk.CTkLabel(root, text="下载状态: 等待开始", font=("微软雅黑", 12), text_color="green", fg_color="transparent", width=280, anchor="w")
label_status.place(x=90, y=371)
bind_status_label(label_status)
output_frame.lift()

#提示信息
btn_help = ctk.CTkButton(root, text="使用帮助", command=show_help_info, width=80, height=25)
btn_help.place(x=560, y=371)

def on_closing():
    persist_config()
    root.destroy()

root.protocol("WM_DELETE_WINDOW", on_closing)

root.mainloop()


