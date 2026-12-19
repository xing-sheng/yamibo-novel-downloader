import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import zipfile
from time import sleep

import customtkinter as ctk
import requests
import tkinter.messagebox as tk_messagebox
from tkinter import filedialog

from .ui_bridge import bind_progress_widgets, update_progress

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
    """获取浏览器版本（支持 Chrome/Edge，优先手动路径+兜底默认路径）"""
    try:
        browser_exe = "chrome.exe" if browser_type == "chrome" else "msedge.exe"
        manual_path = ""
        
        # 1. 优先获取用户手动选择的路径
        if browser_type == "chrome":
            manual_path = chrome_path if 'chrome_path' in globals() and chrome_path else ""
        else:
            manual_path = edge_path if 'edge_path' in globals() and edge_path else ""

        browser_path = None

        # 2. 校验手动路径是否有效
        if manual_path and os.path.exists(manual_path) and manual_path.endswith(browser_exe):
            browser_path = manual_path
            print(f"使用手动选择的{browser_type}路径: {browser_path}")
        else:
            # 3. 手动路径无效/未选择，遍历默认路径
            print(f"手动路径无效/未选择，开始检查{browser_type}默认路径...")
            common_paths = []
            if browser_type == "chrome":
                common_paths = [
                    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
                ]
            else:  # Edge 补充更多默认路径（覆盖不同安装版本）
                common_paths = [
                    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                    r"C:\Users\%USERNAME%\AppData\Local\Microsoft\Edge\Application\msedge.exe",  # 个人用户安装路径
                    r"C:\Program Files\Microsoft\Edge Beta\Application\msedge.exe",  # Beta版
                    r"C:\Program Files\Microsoft\Edge Dev\Application\msedge.exe"     # Dev版
                ]
            
            # 遍历并校验默认路径
            for path in common_paths:
                # 处理%USERNAME%环境变量
                path = os.path.expandvars(path)
                if os.path.exists(path):
                    browser_path = path
                    print(f"找到{browser_type}默认路径: {browser_path}")
                    break

        # 4. 所有路径都找不到，返回None（外层抛异常）
        if not browser_path or not os.path.exists(browser_path):
            print(f"未找到{browser_type}浏览器可执行文件（手动+默认路径均无效）")
            return None

        # ========== 以下为原版本号提取逻辑，无需修改 ==========
        escaped_path = browser_path.replace('\\', '\\\\')
        query = f"name='{escaped_path}'"
        
        result = subprocess.run(
            ["wmic", "datafile", "where", query, "get", "Version", "/value"],
            capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW
        )
        if match := re.search(r"Version=(\d+)\.", result.stdout):
            return match.group(1)

        import winreg
        # 注册表路径
        reg_paths = []
        if browser_type == "chrome":
            reg_paths = [r"SOFTWARE\Google\Chrome\BLBeacon", r"SOFTWARE\Wow6432Node\Google\Chrome\BLBeacon"]
        else:  # Edge
            reg_paths = [r"SOFTWARE\Microsoft\Edge\BLBeacon", r"SOFTWARE\Wow6432Node\Microsoft\Edge\BLBeacon"]
        
        for reg_path in reg_paths:
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path) as key:
                    return winreg.QueryValueEx(key, "version")[0].split('.')[0]
            except:
                continue
    except Exception as e:
        print(f"获取{browser_type}版本失败: {e}")
    return None

def get_latest_driver_version(browser_type, browser_major_version):
    """根据浏览器主版本号获取最新的驱动版本号"""
    try:
        update_progress(0.1, f"正在查询最新{browser_type}驱动版本...")
        # ChromeDriver 使用谷歌官方源
        if browser_type == "chrome":
            url = f"https://googlechromelabs.github.io/chrome-for-testing/LATEST_RELEASE_{browser_major_version}"
            response = requests.get(url, timeout=10)
            response.raise_for_status()
            update_progress(0.2, "找到匹配的Chrome驱动版本")
            return response.text.strip()
        # EdgeDriver 使用微软官方源
        else:
            url = f"https://msedgedriver.microsoft.com/LATEST_RELEASE_{browser_major_version}"
            response = requests.get(url, timeout=10)
            response.raise_for_status()
            update_progress(0.2, "找到匹配的Edge驱动版本")
            return response.text.strip()
    except requests.exceptions.RequestException:
        try:
            # 备用获取稳定版
            if browser_type == "chrome":
                response = requests.get("https://googlechromelabs.github.io/chrome-for-testing/LATEST_RELEASE_STABLE", timeout=10)
            else:
                response = requests.get(f"https://msedgedriver.microsoft.com/LATEST_RELEASE_STABLE", timeout=10)
            
            response.raise_for_status()
            latest_stable = response.text.strip()
            if latest_stable.startswith(browser_major_version + '.'):
                update_progress(0.2, f"找到{browser_type}稳定版驱动版本")
                return latest_stable
        except requests.exceptions.RequestException as e:
            raise Exception(f"无法连接到版本服务器: {e}")
    return None

def get_local_driver_version(browser_type):
    """获取当前目录下驱动的完整版本"""
    driver_exe = "chromedriver.exe" if browser_type == "chrome" else "msedgedriver.exe"
    driver_path = os.path.join(os.path.dirname(sys.executable) if hasattr(sys, '_MEIPASS') else os.getcwd(), driver_exe)
    # 🔥 禁用Selenium Manager，强制使用我们指定的驱动
    # os.environ["SE_DRIVER_MANAGER_ENABLED"] = "false"
    if not os.path.exists(driver_path):
        return "未找到"
    
    try:
        result = subprocess.run(
            [driver_path, "--version"],
            capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW
        )
        # 匹配 ChromeDriver 或 EdgeDriver 版本
        if browser_type == "chrome":
            match =re.search(r"(ChromeDriver) (\d+\.\d+\.\d+\.\d+)", result.stdout)
        else:
            match = re.search(r"(Edge WebDriver|EdgeDriver) (\d+\.\d+\.\d+\.\d+)", result.stdout, re.IGNORECASE)
            
        if match:
            return match.group(2)  # 返回完整版本号
        return "未知版本"
    except Exception as e:
        print(f"获取本地 {browser_type} 驱动版本失败: {e}")
        return "获取失败"

def download_file_with_progress(url, save_path):
    """下载文件并显示进度"""
    response = requests.get(url, stream=True, timeout=30)
    total_size = int(response.headers.get('content-length', 0))
    downloaded_size = 0
    
    with open(save_path, 'wb') as file:
        for chunk in response.iter_content(chunk_size=8192):
            if chunk:
                file.write(chunk)
                downloaded_size += len(chunk)
                progress = 0.3 + (0.5 * downloaded_size / total_size) if total_size > 0 else 0.5
                update_progress(progress, f"正在下载驱动文件: {downloaded_size//1024}KB / {total_size//1024}KB")

def update_driver_thread():
    """驱动更新的线程函数（支持Chrome/Edge）"""
    global progress_window, progress_bar, progress_label
    try:
        browser_type = browser_var.get()
        # 1. 检查浏览器版本
        update_progress(0.0, f"正在检查{browser_type}版本...")
        browser_version = get_browser_version(browser_type)
        if not browser_version:
            raise Exception(f"无法检测到{browser_type}浏览器。请确保已安装{browser_type}，或手动选择{browser_type}路径。")

        update_progress(0.1, f"{browser_type}版本: {browser_version}")
        
        # 2. 获取服务器最新驱动版本
        latest_driver_version = get_latest_driver_version(browser_type, browser_version)
        if not latest_driver_version:
            raise Exception(f"未找到与当前{browser_type}版本完全匹配的驱动。")

        update_progress(0.2, f"最新驱动版本: {latest_driver_version}")
        
        # 3. 获取本地驱动版本并对比
        local_driver_version = get_local_driver_version(browser_type)
        print("本地版本"+local_driver_version)

        if local_driver_version in ["未找到", "获取失败", "未知版本"]:
            update_progress(0.25, f"本地驱动状态: {local_driver_version}，开始下载最新版本...")
        elif local_driver_version == latest_driver_version:
            # 版本一致，直接跳过下载
            update_progress(1.0, "当前已是最新版本，无需更新！")
            sleep(0.5)
            root.after(0, lambda: tk_messagebox.showinfo("无需更新", f"当前{browser_type}驱动版本 {local_driver_version} 已是最新，无需更新！"))
            return  # 终止更新流程
        else:
            update_progress(0.25, f"本地驱动版本: {local_driver_version}，需要更新到 {latest_driver_version}")
        
        # 4. 版本不一致，执行下载流程
        system = platform.system()
        os_name = "win64" if system == "Windows" else "linux64" if system == "Linux" else "mac-x64"
        
        # 构建下载URL
        if browser_type == "chrome":
            download_url = f"https://edgedl.me.gvt1.com/edgedl/chrome/chrome-for-testing/{latest_driver_version}/{os_name}/chromedriver-{os_name}.zip"
        else:  # Edge
            download_url = f"https://msedgedriver.microsoft.com/{latest_driver_version}/edgedriver_{os_name}.zip"

        with tempfile.TemporaryDirectory() as temp_dir:
            zip_path = os.path.join(temp_dir, f"{browser_type}driver.zip")
            
            update_progress(0.3, "开始下载驱动文件...")
            download_file_with_progress(download_url, zip_path)
            
            # 1. 获取文件名（不含路径）
            zip_filename = os.path.basename(zip_path)
            # 2. 获取文件大小（转为 KB 便于阅读，1KB = 1024 字节）
            zip_file_size = os.path.getsize(zip_path) // 1024  # 整除避免小数
            # 3. 打印下载结果（含文件名、完整路径、文件大小）
            print(f"\n✅ 驱动压缩包下载完成！")
            print(f"📄 文件名：{zip_filename}")
            print(f"📁 完整保存路径：{zip_path}")
            print(f"💾 文件大小：约 {zip_file_size} KB")

            update_progress(0.8, "下载完成，正在解压...")
            print("下载完成，正在解压...")
            
            with zipfile.ZipFile(zip_path, 'r') as zip_ref:
                exe_name = "chromedriver.exe" if browser_type == "chrome" else "msedgedriver.exe"
                # 查找可执行文件（适配Edge的edgedriver_win64文件夹）
                exe_info = None
                for info in zip_ref.infolist():
                    # 匹配ChromeDriver直接根目录，或EdgeDriver在edgedriver_win64子目录
                    if info.filename.endswith(exe_name):
                        exe_info = info
                        break
                
                if not exe_info:
                    raise FileNotFoundError(f"在下载的压缩包中未找到 {exe_name} 可执行文件。")
                
                # 解压文件到临时目录
                zip_ref.extract(exe_info, temp_dir)
                # 拼接解压后的完整路径
                extracted_exe_path = os.path.join(temp_dir, exe_info.filename)

            update_progress(0.9, "正在替换驱动文件...")
            target_dir = os.path.dirname(sys.executable) if hasattr(sys, '_MEIPASS') else os.getcwd()
            target_exe_path = os.path.join(target_dir, exe_name)

            if system == "Windows":
                # 结束驱动进程
                subprocess.run(["taskkill", "/F", "/IM", exe_name], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)

            # 复制驱动文件到目标目录
            shutil.copy2(extracted_exe_path, target_exe_path)
            if system != "Windows":
                os.chmod(target_exe_path, 0o755)

        update_progress(1.0, "更新完成！")
        sleep(0.5)
        root.after(0, lambda: tk_messagebox.showinfo("更新成功", f"{browser_type}驱动已成功更新到版本 {latest_driver_version}！"))
        
        if 'label_driver_version' in globals():
            root.after(0, lambda: label_driver_version.configure(text=f"当前{browser_type.capitalize()}Driver版本: {get_local_driver_version(browser_type)}",text_color="orange"))

    except Exception as e:
        # 修复：将异常信息转为字符串，避免闭包作用域问题
        error_msg = str(e)
        root.after(0, lambda: tk_messagebox.showerror("更新失败", f"发生错误: {error_msg}"))
    finally:
        # 确保progress_window正确销毁，避免内存泄漏
        def cleanup():
            global progress_window, progress_bar, progress_label
            if progress_window:
                try:
                    progress_window.destroy()
                except:
                    pass
                progress_window = None
                progress_bar = None
                progress_label = None
        root.after(0, cleanup)

def update_driver():
    """启动带进度条的驱动更新"""
    create_progress_window(f"{browser_var.get().capitalize()}Driver更新")
    update_thread = threading.Thread(target=update_driver_thread, daemon=True)
    update_thread.start()
