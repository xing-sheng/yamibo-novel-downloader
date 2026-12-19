import ctypes
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import zipfile
from ctypes import wintypes
from time import sleep

import customtkinter as ctk
import requests
import tkinter.messagebox as tk_messagebox
from tkinter import filedialog

from .error_messages import format_user_error
from .ui_bridge import bind_progress_widgets, show_error, update_progress, update_status
from .utils import find_browser_executable

logger = logging.getLogger(__name__)

root = None
config = None
browser_var = None
chrome_path = ""
edge_path = ""
label_chrome_path = None
label_edge_path = None
label_driver_version = None
progress_window = None
progress_bar = None
progress_label = None

_driver_update_lock = threading.Lock()


class _VSFixedFileInfo(ctypes.Structure):
    _fields_ = [
        ("dwSignature", wintypes.DWORD),
        ("dwStrucVersion", wintypes.DWORD),
        ("dwFileVersionMS", wintypes.DWORD),
        ("dwFileVersionLS", wintypes.DWORD),
        ("dwProductVersionMS", wintypes.DWORD),
        ("dwProductVersionLS", wintypes.DWORD),
        ("dwFileFlagsMask", wintypes.DWORD),
        ("dwFileFlags", wintypes.DWORD),
        ("dwFileOS", wintypes.DWORD),
        ("dwFileType", wintypes.DWORD),
        ("dwFileSubtype", wintypes.DWORD),
        ("dwFileDateMS", wintypes.DWORD),
        ("dwFileDateLS", wintypes.DWORD),
    ]


def _get_windows_file_version(file_path):
    """通过 Windows 原生 version.dll 读取可执行文件版本号（不依赖已废弃的 wmic）。"""
    if os.name != "nt" or not file_path or not os.path.isfile(file_path):
        return None
    try:
        version_dll = ctypes.windll.version
        size = version_dll.GetFileVersionInfoSizeW(file_path, None)
        if not size:
            return None
        buf = ctypes.create_string_buffer(size)
        if not version_dll.GetFileVersionInfoW(file_path, 0, size, buf):
            return None
        lplp_buffer = ctypes.c_void_p()
        pu_len = wintypes.UINT()
        if not version_dll.VerQueryValueW(buf, "\\", ctypes.byref(lplp_buffer), ctypes.byref(pu_len)):
            return None
        if not lplp_buffer.value or pu_len.value < ctypes.sizeof(_VSFixedFileInfo):
            return None
        info = ctypes.cast(lplp_buffer, ctypes.POINTER(_VSFixedFileInfo)).contents
        major = (info.dwFileVersionMS >> 16) & 0xFFFF
        minor = info.dwFileVersionMS & 0xFFFF
        build = (info.dwFileVersionLS >> 16) & 0xFFFF
        rev = info.dwFileVersionLS & 0xFFFF
        if major > 0:
            return f"{major}.{minor}.{build}.{rev}"
    except Exception as e:
        logger.debug(f"读取文件版本属性失败：{file_path} err={e}")
    return None


def _get_version_from_sibling_dir(browser_path):
    """Chrome/Edge 的 Application 目录下通常存在以完整版本号命名的子目录。"""
    if not browser_path or not os.path.isfile(browser_path):
        return None
    try:
        parent = os.path.dirname(browser_path)
        versions = []
        for entry in os.listdir(parent):
            if re.match(r"^\d+\.\d+\.\d+\.\d+$", entry) and os.path.isdir(os.path.join(parent, entry)):
                versions.append(tuple(int(x) for x in entry.split(".")))
        if versions:
            latest = max(versions)
            return ".".join(str(x) for x in latest)
    except Exception:
        pass
    return None


def _decode_version_response(response):
    """兼容微软接口可能返回的 UTF-16LE / BOM 文本并提取干净版本号。"""
    raw = response.content or b""
    if b"\x00" in raw:
        text = raw.decode("utf-16", errors="ignore")
    else:
        text = raw.decode("utf-8", errors="ignore")
    text = text.strip("\ufeff\x00 \r\n\t")
    match = re.search(r"(\d+\.\d+\.\d+\.\d+)", text)
    return match.group(1) if match else text


def _detect_os_driver_arch():
    system = platform.system()
    if system == "Windows":
        arch = (os.environ.get("PROCESSOR_ARCHITEW6432") or platform.machine() or "").lower()
        return "win64" if ("64" in arch or "amd64" in arch or "arm64" in arch) else "win32"
    if system == "Linux":
        return "linux64"
    return "mac-arm64" if platform.machine().lower() == "arm64" else "mac-x64"


def _refresh_driver_version_label(browser_type):
    if root is not None and label_driver_version is not None:
        ver_text = get_local_driver_version(browser_type)
        root.after(
            0,
            lambda: label_driver_version.configure(
                text=f"当前{browser_type.capitalize()}Driver版本: {ver_text}",
                text_color="orange",
            ),
        )


def save_config(config_obj):
    from .utils import save_config as _save_config
    if browser_var is not None:
        config_obj["selected_browser"] = browser_var.get()
    config_obj["chrome_path"] = chrome_path
    config_obj["edge_path"] = edge_path
    _save_config(config_obj)


def create_progress_window(title="更新驱动"):
    global progress_window, progress_bar, progress_label
    progress_window = ctk.CTkToplevel(root)
    progress_window.title(title)
    progress_window.geometry("400x120")
    progress_window.resizable(False, False)
    progress_window.transient(root)
    progress_window.grab_set()

    progress_bar = ctk.CTkProgressBar(progress_window, width=350, height=20)
    progress_bar.place(x=25, y=30)
    progress_bar.set(0)

    progress_label = ctk.CTkLabel(progress_window, text="准备开始...", font=("微软雅黑", 12))
    progress_label.place(x=25, y=70)

    bind_progress_widgets(progress_window, progress_bar, progress_label)
    return progress_window


# --- 浏览器路径选择函数 ---
def select_chrome_path():
    """选择Chrome浏览器可执行文件路径"""
    global chrome_path
    file_path = filedialog.askopenfilename(
        title="选择Chrome浏览器可执行文件",
        filetypes=[("可执行文件", "chrome.exe"), ("所有文件", "*.*")]
    )
    if file_path:
        chrome_path = file_path
        label_chrome_path.configure(text=f"{chrome_path}")
        save_config(config)


def select_edge_path():
    """选择Edge浏览器可执行文件路径"""
    global edge_path
    file_path = filedialog.askopenfilename(
        title="选择Edge浏览器可执行文件",
        filetypes=[("可执行文件", "msedge.exe"), ("所有文件", "*.*")]
    )
    if file_path:
        edge_path = file_path
        label_edge_path.configure(text=f"{edge_path}")
        save_config(config)


# --- 浏览器版本和驱动更新相关函数（支持Chrome/Edge）---
def get_browser_version(browser_type):
    """获取浏览器主版本号（支持 Chrome/Edge，Win10/Win11 全兼容，无 wmic 依赖）"""
    try:
        manual_path = chrome_path if browser_type == "chrome" else edge_path
        browser_path = find_browser_executable(browser_type, manual_path)

        if browser_path:
            # 1. Windows 原生 version.dll 读取 exe 文件版本属性
            full_ver = _get_windows_file_version(browser_path)
            if full_ver:
                return full_ver.split(".")[0]

            # 2. 同级版本号子目录兜底（如 159.0.4402.55）
            sibling_ver = _get_version_from_sibling_dir(browser_path)
            if sibling_ver:
                return sibling_ver.split(".")[0]

        # 3. 注册表 BLBeacon 兜底（同时检查 HKCU 与 HKLM）
        if os.name == "nt":
            import winreg
            if browser_type == "chrome":
                reg_paths = [
                    r"SOFTWARE\Google\Chrome\BLBeacon",
                    r"SOFTWARE\Wow6432Node\Google\Chrome\BLBeacon",
                ]
            else:
                reg_paths = [
                    r"SOFTWARE\Microsoft\Edge\BLBeacon",
                    r"SOFTWARE\Wow6432Node\Microsoft\Edge\BLBeacon",
                ]

            for root_key in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                for reg_path in reg_paths:
                    try:
                        with winreg.OpenKey(root_key, reg_path) as key:
                            ver_val = str(winreg.QueryValueEx(key, "version")[0]).strip()
                            if ver_val and ver_val[0].isdigit():
                                return ver_val.split(".")[0]
                    except OSError:
                        continue
    except Exception as e:
        logger.warning(f"获取 {browser_type} 浏览器版本失败：{e}")
    return None


def get_latest_driver_version(browser_type, browser_major_version, interactive=True):
    """根据浏览器主版本号获取对应主版本的最新驱动版本号"""
    def _report(val, msg):
        if interactive:
            update_progress(val, msg)
        else:
            update_status(msg)

    try:
        _report(0.1, f"正在查询 {browser_type} {browser_major_version} 匹配驱动...")
        if browser_type == "chrome":
            url = f"https://googlechromelabs.github.io/chrome-for-testing/LATEST_RELEASE_{browser_major_version}"
        else:
            url = f"https://msedgedriver.microsoft.com/LATEST_RELEASE_{browser_major_version}"
        response = requests.get(url, timeout=12)
        response.raise_for_status()
        ver = _decode_version_response(response)
        if ver:
            _report(0.2, f"找到匹配的 {browser_type} 驱动版本：{ver}")
            return ver
    except requests.exceptions.RequestException:
        try:
            if browser_type == "chrome":
                fallback_url = "https://googlechromelabs.github.io/chrome-for-testing/LATEST_RELEASE_STABLE"
            else:
                fallback_url = "https://msedgedriver.microsoft.com/LATEST_RELEASE_STABLE"
            response = requests.get(fallback_url, timeout=12)
            response.raise_for_status()
            latest_stable = _decode_version_response(response)
            if latest_stable.startswith(f"{browser_major_version}."):
                _report(0.2, f"找到 {browser_type} 稳定版匹配驱动：{latest_stable}")
                return latest_stable
        except requests.exceptions.RequestException as e:
            raise Exception(f"无法连接到版本服务器: {e}")
    return None


def get_local_driver_version(browser_type):
    """获取当前目录下驱动的完整版本"""
    driver_exe = "chromedriver.exe" if browser_type == "chrome" else "msedgedriver.exe"
    driver_path = os.path.join(
        os.path.dirname(sys.executable) if hasattr(sys, '_MEIPASS') else os.getcwd(),
        driver_exe,
    )
    if not os.path.exists(driver_path):
        return "未找到"

    try:
        result = subprocess.run(
            [driver_path, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if browser_type == "chrome":
            match = re.search(r"(ChromeDriver)\s+(\d+\.\d+\.\d+\.\d+)", result.stdout)
        else:
            match = re.search(r"(Edge WebDriver|EdgeDriver)\s+(\d+\.\d+\.\d+\.\d+)", result.stdout, re.IGNORECASE)

        if match:
            return match.group(2)
        return "未知版本"
    except Exception as e:
        logger.warning(f"获取本地 {browser_type} 驱动版本失败: {e}")
        return "获取失败"


def get_driver_major_version(browser_type):
    ver = get_local_driver_version(browser_type)
    if re.match(r"^\d+\.", ver):
        return ver.split(".")[0]
    return None


def download_file_with_progress(url, save_path, interactive=True):
    """下载文件并显示进度"""
    response = requests.get(url, stream=True, timeout=30)
    response.raise_for_status()
    total_size = int(response.headers.get("content-length", 0))
    downloaded_size = 0
    last_reported_pct = -1

    with open(save_path, "wb") as file:
        for chunk in response.iter_content(chunk_size=16384):
            if chunk:
                file.write(chunk)
                downloaded_size += len(chunk)
                if interactive:
                    progress = 0.3 + (0.5 * downloaded_size / total_size) if total_size > 0 else 0.5
                    update_progress(progress, f"正在下载驱动文件: {downloaded_size // 1024}KB / {total_size // 1024}KB")
                elif total_size > 0:
                    pct = int(downloaded_size * 100 / total_size)
                    if pct - last_reported_pct >= 15 or pct == 100:
                        last_reported_pct = pct
                        update_status(f"正在自动更新驱动 ({pct}%)...")


def _install_matching_driver(browser_type, browser_version, latest_driver_version, interactive=True):
    def _report(val, msg):
        if interactive:
            update_progress(val, msg)
        else:
            update_status(msg)

    system = platform.system()
    os_name = _detect_os_driver_arch()

    if browser_type == "chrome":
        download_url = (
            f"https://edgedl.me.gvt1.com/edgedl/chrome/chrome-for-testing/"
            f"{latest_driver_version}/{os_name}/chromedriver-{os_name}.zip"
        )
    else:
        download_url = f"https://msedgedriver.microsoft.com/{latest_driver_version}/edgedriver_{os_name}.zip"

    with tempfile.TemporaryDirectory(prefix="yufi_drv_") as temp_dir:
        zip_path = os.path.join(temp_dir, f"{browser_type}driver.zip")

        _report(0.3, "正在下载匹配版本的驱动...")
        download_file_with_progress(download_url, zip_path, interactive=interactive)

        _report(0.8, "下载完成，正在解压驱动...")
        with zipfile.ZipFile(zip_path, "r") as zip_ref:
            exe_name = "chromedriver.exe" if browser_type == "chrome" else "msedgedriver.exe"
            exe_info = None
            for info in zip_ref.infolist():
                if info.filename.endswith(exe_name):
                    exe_info = info
                    break
            if not exe_info:
                raise FileNotFoundError(f"在下载的压缩包中未找到 {exe_name} 可执行文件。")
            zip_ref.extract(exe_info, temp_dir)
            extracted_exe_path = os.path.join(temp_dir, exe_info.filename)

        _report(0.9, "正在替换驱动文件...")
        target_dir = os.path.dirname(sys.executable) if hasattr(sys, '_MEIPASS') else os.getcwd()
        target_exe_path = os.path.join(target_dir, exe_name)

        if system == "Windows":
            subprocess.run(
                ["taskkill", "/F", "/IM", exe_name],
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )

        shutil.copy2(extracted_exe_path, target_exe_path)
        if system != "Windows":
            os.chmod(target_exe_path, 0o755)

    _refresh_driver_version_label(browser_type)
    logger.info(f"{browser_type} 驱动已更新至 {latest_driver_version}（匹配浏览器 {browser_version}）")


def ensure_driver_ready(browser_type, *, interactive=False, raise_on_error=True):
    """确保本地驱动存在且主版本号与本机浏览器一致；仅在不一致/缺失时联网自动下载。"""
    with _driver_update_lock:
        browser_major = get_browser_version(browser_type)
        if not browser_major:
            err = Exception(f"无法检测到{browser_type}浏览器。请确保已安装{browser_type}，或手动选择{browser_type}路径。")
            if raise_on_error:
                raise err
            logger.warning(str(err))
            return False

        local_full = get_local_driver_version(browser_type)
        local_major = local_full.split(".")[0] if re.match(r"^\d+\.", local_full) else None

        # 静默模式：主版本号一致则直接放行（0 网络请求、0 延迟）
        if not interactive and local_major == browser_major:
            logger.info(f"驱动版本校验通过：{browser_type} 浏览器 {browser_major} / 本地驱动 {local_full}")
            return True

        try:
            if not interactive:
                if local_major is None:
                    update_status(f"未找到 {browser_type} 驱动，正在自动下载 {browser_major} 版...")
                else:
                    update_status(f"检测到 {browser_type} 已升级到 {browser_major}，正在自动更新驱动...")
            else:
                update_progress(0.1, f"{browser_type} 浏览器主版本: {browser_major}")

            latest_driver_version = get_latest_driver_version(browser_type, browser_major, interactive=interactive)
            if not latest_driver_version:
                raise Exception(f"未找到与当前{browser_type}版本完全匹配的驱动。")

            if local_full == latest_driver_version:
                if interactive:
                    update_progress(1.0, "当前已是最新版本，无需更新！")
                    sleep(0.4)
                    if root is not None:
                        root.after(
                            0,
                            lambda: tk_messagebox.showinfo(
                                "无需更新",
                                f"当前 {browser_type} 驱动版本 {local_full} 已是最新匹配版本，无需更新！",
                            ),
                        )
                return True

            _install_matching_driver(browser_type, browser_major, latest_driver_version, interactive=interactive)

            if interactive:
                update_progress(1.0, "更新完成！")
                sleep(0.4)
                if root is not None:
                    root.after(
                        0,
                        lambda: tk_messagebox.showinfo(
                            "更新成功",
                            f"{browser_type} 驱动已自动匹配更新至 {latest_driver_version}！",
                        ),
                    )
            else:
                update_status(f"{browser_type} 驱动已自动更新至 {latest_driver_version}")
            return True
        except Exception as e:
            if raise_on_error:
                raise
            logger.warning(f"后台自动更新 {browser_type} 驱动失败：{e}")
            update_status("驱动版本不匹配（自动更新失败，请手动更新）", "red")
            return False


def update_driver_thread():
    """手动点击「更新浏览器驱动」的线程函数"""
    global progress_window, progress_bar, progress_label
    try:
        browser_type = browser_var.get()
        update_progress(0.0, f"正在检查 {browser_type} 版本...")
        ensure_driver_ready(browser_type, interactive=True, raise_on_error=True)
    except Exception as e:
        cur_browser = browser_var.get() if browser_var is not None else ""
        cur_driver = "chromedriver.exe" if cur_browser == "chrome" else "msedgedriver.exe"
        app_dir = os.path.dirname(sys.executable) if hasattr(sys, '_MEIPASS') else os.getcwd()
        logger.error(f"手动更新驱动失败：{e}")
        err_title, status_short, err_dialog = format_user_error(
            e,
            browser_type=cur_browser,
            driver_exe=cur_driver,
            log_path=os.path.join(app_dir, "crawl_log.log"),
            stage="driver_update",
        )
        update_status(status_short, "red")
        show_error(err_title, err_dialog)
    finally:
        def cleanup():
            global progress_window, progress_bar, progress_label
            if progress_window:
                try:
                    progress_window.destroy()
                except Exception:
                    pass
                progress_window = None
                progress_bar = None
                progress_label = None
        if root is not None:
            root.after(0, cleanup)


def update_driver():
    """启动带进度条的手动驱动更新"""
    if _driver_update_lock.locked():
        tk_messagebox.showinfo("提示", "驱动正在自动更新中，请稍候片刻。")
        return
    create_progress_window(f"{browser_var.get().capitalize()}Driver更新")
    update_thread = threading.Thread(target=update_driver_thread, daemon=True)
    update_thread.start()


def auto_check_driver_on_startup():
    """启动后后台静默检查：仅在缺少驱动或主版本不一致时自动更新，不弹窗打扰用户。"""
    def _worker():
        if browser_var is None:
            return
        browser_type = browser_var.get()
        browser_major = get_browser_version(browser_type)
        driver_major = get_driver_major_version(browser_type)
        if not browser_major or driver_major == browser_major:
            return
        logger.info(
            f"启动静默检测发现驱动不匹配：{browser_type} 浏览器={browser_major}, 本地驱动={driver_major}，开始后台自动更新"
        )
        ensure_driver_ready(browser_type, interactive=False, raise_on_error=False)

    threading.Thread(target=_worker, daemon=True).start()
