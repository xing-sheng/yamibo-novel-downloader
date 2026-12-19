import os
import re
import zipfile

import requests
from selenium.common.exceptions import (
    InvalidSessionIdException,
    NoSuchWindowException,
    SessionNotCreatedException,
    TimeoutException,
    WebDriverException,
)


def clean_raw_error(err, max_len=180):
    """剥离冗长的 Selenium Stacktrace、十六进制地址和文档链接，只保留核心摘要。"""
    text = str(err or "").strip()
    if not text:
        return "未知错误"

    # 截断 Stacktrace 及后续无意义的符号地址
    text = re.split(r"\bStacktrace\s*:", text, maxsplit=1, flags=re.IGNORECASE)[0]
    # 去掉 Selenium 官方排查链接套话
    text = re.sub(
        r"For documentation on this error,\s*please visit:\s*\S+",
        "",
        text,
        flags=re.IGNORECASE,
    )
    # 去掉 Session info / (No symbol) 等噪声行
    cleaned_lines = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.match(r"^\(No symbol\)|^0x[0-9a-fA-F]+$", line):
            continue
        while line.lower().startswith("message:"):
            line = line[8:].strip()
        line = re.sub(r"\s*\(Session info:.*?\)\s*$", "", line, flags=re.IGNORECASE)
        if line:
            cleaned_lines.append(line)

    summary = "；".join(cleaned_lines[:2]).strip("；; ")
    if not summary:
        summary = type(err).__name__ if isinstance(err, BaseException) else "未知错误"
    if len(summary) > max_len:
        summary = summary[:max_len] + "..."
    return summary


def _build_dialog(reason, suggestions, detail="", log_paths=None):
    parts = [f"原因：{reason}"]
    if suggestions:
        numbered = "\n".join(f"{idx}. {item}" for idx, item in enumerate(suggestions, 1))
        parts.append(f"建议处理：\n{numbered}")
    if detail:
        parts.append(f"技术摘要：{detail}")
    if log_paths:
        existing = [p for p in log_paths if p]
        if existing:
            parts.append("详细日志：" + " / ".join(os.path.basename(p) for p in existing))
    return "\n\n".join(parts)


def format_user_error(err, *, browser_type="", driver_exe="", log_path="", driver_log_path="", driver_tail="", stage="download"):
    """将技术异常分类转为友好中文提示，返回 (弹窗标题, 状态栏短提示, 弹窗正文)。"""
    raw = str(err or "")
    raw_lower = raw.lower()
    detail = clean_raw_error(err)
    browser_label = "Chrome" if browser_type == "chrome" else "Edge" if browser_type == "edge" else "浏览器"
    driver_name = driver_exe or ("chromedriver.exe" if browser_type == "chrome" else "msedgedriver.exe")
    title = "驱动更新失败" if stage == "driver_update" else "下载失败"
    logs = [log_path, driver_log_path]

    # 1. 驱动版本与浏览器版本不匹配
    ver_match = re.search(
        r"only supports.*?version\s+(\d+(?:\.\d+)*).*?current browser version is\s+(\d+(?:\.\d+)*)",
        raw,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if ver_match or ("only supports" in raw_lower and "version" in raw_lower):
        if ver_match:
            drv_ver, brw_ver = ver_match.group(1), ver_match.group(2)
            reason = f"本机 {browser_label} 浏览器已升级到 {brw_ver}，但当前驱动（{driver_name}）仅支持 {drv_ver} 版。"
        else:
            reason = f"当前 {driver_name} 版本与本机 {browser_label} 浏览器版本不一致。"
        return (
            "驱动版本不匹配",
            "驱动版本过旧，请先更新驱动",
            _build_dialog(
                reason,
                [
                    "点击界面「帮助 / 设置」中的「检查 / 重下驱动」，自动下载匹配版本。",
                    "更新完成后重新点击「开始下载」。",
                ],
                log_paths=[log_path],
            ),
        )

    # 2. 驱动文件不存在
    if "驱动文件不存在" in raw or "nosuchdriverexception" in raw_lower or "executable needs to be in path" in raw_lower:
        return (
            "缺少浏览器驱动",
            f"未找到 {driver_name}",
            _build_dialog(
                f"在程序同级目录下未找到 {driver_name}。",
                [
                    "点击界面「帮助 / 设置」中的「检查 / 重下驱动」自动下载。",
                    "如果你是从压缩包打开的软件，请先将整个压缩包完整解压到普通文件夹再运行。",
                ],
                log_paths=[log_path],
            ),
        )

    # 3. 找不到浏览器可执行文件
    if (
        "无法检测到" in raw
        or "cannot find" in raw_lower and "binary" in raw_lower
        or "no chrome binary" in raw_lower
        or "no edge binary" in raw_lower
    ):
        return (
            f"未找到 {browser_label} 浏览器",
            f"未检测到 {browser_label} 浏览器",
            _build_dialog(
                f"未在本机找到可用的 {browser_label} 浏览器可执行文件。",
                [
                    f"确认电脑已安装 {browser_label}，或切换为另一款已安装的浏览器（Chrome / Edge）。",
                    f"如果 {browser_label} 安装在自定义位置，请打开「帮助 / 设置」手动指定 {browser_label} 浏览器路径。",
                ],
                log_paths=[log_path],
            ),
        )

    # 4. 浏览器启动即闪退 / DevToolsActivePort / SessionNotCreated
    if (
        isinstance(err, SessionNotCreatedException)
        or "instance exited" in raw_lower
        or "devtoolsactiveport" in raw_lower
        or "session not created" in raw_lower
    ):
        extra_detail = detail
        if driver_tail:
            first_tail = clean_raw_error(driver_tail, max_len=140)
            if first_tail and first_tail not in extra_detail:
                extra_detail = f"{extra_detail}\n驱动日志：{first_tail}"
        return (
            "浏览器启动失败",
            f"{browser_label} 启动闪退",
            _build_dialog(
                f"{browser_label} 浏览器拉起后异常退出，未能建立自动化连接。",
                [
                    "请确认已将软件完整解压到普通目录（不要在压缩包内直接双击，也不要放到 C:\\Program Files）。",
                    f"尝试先完全关闭后台残留的 {browser_label} 进程，或切换另一款浏览器（Chrome / Edge）再试。",
                    "若电脑装有 360、火绒等安全软件，请检查是否拦截了浏览器或驱动启动。",
                    f"也可打开「帮助 / 设置」点击「检查 / 重下驱动」，确保 {driver_name} 为最新匹配版本。",
                ],
                detail=extra_detail,
                log_paths=logs,
            ),
        )

    # 5. 运行中途窗口被关闭或连接断开
    if (
        isinstance(err, (NoSuchWindowException, InvalidSessionIdException))
        or "no such window" in raw_lower
        or "target window already closed" in raw_lower
        or "chrome not reachable" in raw_lower
        or "invalid session id" in raw_lower
        or "disconnected" in raw_lower
    ):
        return (
            "浏览器连接中断",
            "浏览器窗口已关闭或断开",
            _build_dialog(
                "抓取过程中浏览器窗口被关闭或意外断开。",
                [
                    "请重新点击「开始下载」，下载期间不要手动关闭自动弹出的浏览器窗口。",
                    "如果不想看到浏览器窗口，可先勾选「隐藏浏览器窗口」。",
                ],
                log_paths=[log_path],
            ),
        )

    # 6. 超时错误
    if (
        isinstance(err, (TimeoutException, requests.exceptions.Timeout))
        or "timed out" in raw_lower
        or "timeout" in raw_lower
        or "err_timed_out" in raw_lower
    ):
        return (
            "连接超时",
            "网络连接或页面加载超时",
            _build_dialog(
                "访问目标页面或服务器超时，长时间未收到响应。",
                [
                    "检查本机网络是否正常；如果开启了代理/加速器，请确认其可用或尝试切换节点。",
                    "百合会论坛偶发响应较慢，可稍等片刻后重试。",
                ],
                detail=detail,
                log_paths=[log_path],
            ),
        )

    # 7. 网络连接 / 代理 / SSL 错误
    if (
        isinstance(err, (requests.exceptions.ConnectionError, requests.exceptions.SSLError, requests.exceptions.ProxyError))
        or "无法连接到版本服务器" in raw
        or "connectionerror" in raw_lower
        or "sslerror" in raw_lower
        or "proxyerror" in raw_lower
        or "err_connection" in raw_lower
        or "err_name_not_resolved" in raw_lower
        or "err_proxy" in raw_lower
        or "max retries exceeded" in raw_lower
    ):
        return (
            "网络连接失败",
            "无法连接到服务器",
            _build_dialog(
                "无法连接到目标网站或驱动下载服务器。",
                [
                    "检查电脑是否已联网，并确认能在浏览器中正常打开百合会。",
                    "如使用了代理或 VPN，请检查代理状态或暂时关闭后重试。",
                ],
                detail=detail,
                log_paths=[log_path],
            ),
        )

    # 8. 论坛登录失败
    if any(k in raw for k in ("仍提示未登录", "登录入口", "登录弹窗", "登录按钮")):
        return (
            "论坛登录失败",
            "论坛登录失败，请检查账号密码",
            _build_dialog(
                detail,
                [
                    "核对输入的论坛用户名/邮箱和密码是否正确。",
                    "取消勾选「隐藏浏览器窗口」后重试，便于观察是否触发了验证码或安全验证。",
                    "若论坛临时限流，请稍后再试。",
                ],
                log_paths=[log_path],
            ),
        )

    # 9. 目录识别导致无正文
    if "检测到目录，但没有成功提取到任何章节正文" in raw:
        return (
            "目录提取为空",
            "目录识别未提取到正文",
            _build_dialog(
                "程序识别到了帖子中的链接作为目录，但未能从中提取出有效章节正文（可能是非目录跳转链接干扰）。",
                [
                    "勾选界面上的「不识别目录」，然后重新点击「开始下载」（将直接按作者全部发言抓取）。",
                ],
                log_paths=[log_path],
            ),
        )

    # 10. URL / 帖子结构解析失败
    if any(k in raw for k in ("提取tid", "只看该作者", "authorid", "未找到章节", "EPUB内容为空")):
        return (
            "页面解析失败",
            "未能解析该链接内容",
            _build_dialog(
                detail,
                [
                    "确认粘贴的是完整有效的小说目录页（新站）或帖子链接（论坛）。",
                    "如果该论坛帖子需要权限/积分才能查看，请确认当前账号有权限正常浏览该帖。",
                ],
                log_paths=[log_path],
            ),
        )

    # 11. 驱动更新压缩包损坏或未找到匹配版本
    if isinstance(err, zipfile.BadZipFile) or "not a zip file" in raw_lower:
        return (
            "驱动压缩包损坏",
            "驱动下载不完整，请重试",
            _build_dialog(
                "下载到的驱动压缩包不完整或已损坏，通常是网络波动引起。",
                [
                    "重新点击「更新浏览器驱动」再试一次。",
                ],
                log_paths=[log_path],
            ),
        )
    if "未找到与当前" in raw and "匹配的驱动" in raw:
        return (
            "未找到匹配驱动",
            "暂未找到匹配版本的驱动",
            _build_dialog(
                detail,
                [
                    "可能是浏览器刚更新到极新版本、官方驱动镜像尚未同步，或网络访问版本列表受限。",
                    "可稍后重试，或切换另一款浏览器（Chrome / Edge）使用。",
                ],
                log_paths=[log_path],
            ),
        )

    # 12. 权限 / 文件被占用 / 磁盘空间不足
    if (
        isinstance(err, PermissionError)
        or "permission denied" in raw_lower
        or "access is denied" in raw_lower
        or "errno 13" in raw_lower
    ):
        return (
            "文件写入权限不足",
            "文件被占用或无写入权限",
            _build_dialog(
                "无法写入目标文件（目标目录缺少权限，或同名文件/驱动正被其他程序占用）。",
                [
                    "请将保存位置选在桌面或 D 盘等普通文件夹（避开 C:\\Program Files 等系统目录）。",
                    "若正在打开同名 TXT/EPUB 或后台残留驱动进程，请先关闭后重试。",
                ],
                detail=detail,
                log_paths=[log_path],
            ),
        )
    if "no space left" in raw_lower or "errno 28" in raw_lower or "not enough space" in raw_lower:
        return (
            "磁盘空间不足",
            "目标磁盘或系统盘空间不足",
            _build_dialog(
                "目标保存目录或系统临时目录所在磁盘剩余空间不足。",
                [
                    "清理磁盘空间，或将「保存位置」更换到剩余空间充足的磁盘后再试。",
                ],
                log_paths=[log_path],
            ),
        )

    # 13. 其他 WebDriver 异常兜底
    if isinstance(err, WebDriverException):
        return (
            "浏览器运行异常",
            "浏览器自动化执行出错",
            _build_dialog(
                f"{browser_label} 浏览器运行过程中发生异常。",
                [
                    "尝试重新点击「开始下载」，或打开「帮助 / 设置」点击「检查 / 重下驱动」。",
                    "若问题反复出现，请将同目录下的日志文件反馈排查。",
                ],
                detail=detail,
                log_paths=logs,
            ),
        )

    # 14. 通用兜底
    return (
        title,
        detail[:40] if detail else "任务执行失败",
        _build_dialog(
            "执行过程中发生未预期的异常。",
            [
                "请重试一次；若问题持续，请将程序同目录下的 crawl_log.log 发给开发者排查。",
            ],
            detail=detail,
            log_paths=[log_path],
        ),
    )
