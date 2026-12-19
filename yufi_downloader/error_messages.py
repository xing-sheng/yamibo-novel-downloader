import os
import re

import requests

from .login import ForumLoginRequiredError


def clean_raw_error(err, max_len=180):
    """提取异常的干净单行核心摘要。"""
    text = str(err or "").strip()
    if not text:
        return "未知错误"
    cleaned_lines = [line.strip() for line in text.splitlines() if line.strip()]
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


def format_user_error(err, *, log_path="", stage="download"):
    """将异常分类转为友好中文提示，返回 (弹窗标题, 状态栏短提示, 弹窗正文)。"""
    raw = str(err or "")
    raw_lower = raw.lower()
    detail = clean_raw_error(err)

    # 1. 需要内置网页登录
    if isinstance(err, ForumLoginRequiredError):
        return (
            "需要登录百合会论坛",
            "请先完成论坛登录",
            _build_dialog(
                detail,
                [
                    "点击界面上的「登录百合会论坛」，在软件内部完成登录后会自动保存登录态。",
                ],
                log_paths=[log_path],
            ),
        )

    # 2. 论坛登录失败 / 账号密码错误
    if any(k in raw for k in ("登录失败", "仍提示未登录", "密码错误", "账号不存在", "安全提问")):
        return (
            "论坛登录失败",
            "论坛登录失败，请检查账号密码",
            _build_dialog(
                detail,
                [
                    "核对输入的论坛用户名/邮箱和密码是否正确。",
                    "也可以直接点击界面上的「登录百合会论坛」手动完成登录（支持处理验证码与安全提问）。",
                ],
                log_paths=[log_path],
            ),
        )

    # 3. 超时错误
    if isinstance(err, requests.exceptions.Timeout) or "timed out" in raw_lower or "timeout" in raw_lower:
        return (
            "连接超时",
            "网络连接超时，请重试",
            _build_dialog(
                "访问百合会服务器超时，长时间未收到响应。",
                [
                    "检查本机网络是否正常；如果开启了代理/加速器，请确认其可用或切换节点。",
                    "百合会偶发响应较慢，可稍等片刻后重试。",
                ],
                detail=detail,
                log_paths=[log_path],
            ),
        )

    # 4. 网络连接 / 代理 / SSL / HTTP 错误
    if (
        isinstance(err, (requests.exceptions.ConnectionError, requests.exceptions.SSLError, requests.exceptions.ProxyError))
        or "connectionerror" in raw_lower
        or "sslerror" in raw_lower
        or "proxyerror" in raw_lower
        or "max retries exceeded" in raw_lower
    ):
        return (
            "网络连接失败",
            "无法连接到百合会服务器",
            _build_dialog(
                "无法连接到百合会网站（网络断开、代理异常或证书校验失败）。",
                [
                    "检查电脑是否已联网，并确认能正常打开百合会网页。",
                    "如使用了代理或 VPN，请检查代理状态或暂时关闭后重试。",
                ],
                detail=detail,
                log_paths=[log_path],
            ),
        )

    if isinstance(err, requests.exceptions.HTTPError) or "405" in raw or "429" in raw or "频率限制" in raw:
        code_match = re.search(r"\b(\d{3})\b", raw)
        status_code = code_match.group(1) if code_match else ""
        if status_code in ("405", "429") or "频率限制" in raw:
            return (
                f"触发访问频率限制{f' (HTTP {status_code})' if status_code else ''}",
                "触发新站限流，请等待几分钟后重试",
                _build_dialog(
                    "短时间内请求较多触发了百合会新站的临时防刷限流，程序已自动停止请求以防延长冷却。",
                    [
                        "请等待 2～5 分钟后再重新下载或点击书库「更新」。",
                        "若连续下载多本长篇新站小说，建议每本之间稍停片刻。",
                    ],
                    detail=detail,
                    log_paths=[log_path],
                ),
            )
        return (
            f"服务器返回异常{f' ({status_code})' if status_code else ''}",
            f"页面访问失败 (HTTP {status_code})" if status_code else "页面访问失败",
            _build_dialog(
                f"百合会服务器返回 HTTP {status_code or '错误'}，无法获取页面内容。",
                [
                    "确认该链接可以正常打开，且没有被删除或设为无权访问。",
                    "若是论坛帖子，可尝试点击「登录百合会论坛」刷新登录态后重试。",
                ],
                detail=detail,
                log_paths=[log_path],
            ),
        )

    # 5. 目录识别导致无正文
    if "检测到目录，但没有成功提取到任何章节正文" in raw:
        return (
            "目录提取为空",
            "目录识别未提取到正文",
            _build_dialog(
                "程序识别到了帖子中的链接作为目录，但未能从中提取出有效章节正文（可能是非目录跳转链接干扰）。",
                [
                    "将界面上的「按目录 / 全楼层」切换为「全楼层」，然后重新点击「开始下载」（将直接按作者全部发言抓取）。",
                ],
                log_paths=[log_path],
            ),
        )

    # 6. 页面解析失败
    if any(k in raw for k in ("提取tid", "只看该作者", "authorid", "未找到章节", "EPUB内容为空")):
        return (
            "页面解析失败",
            "未能解析该链接内容",
            _build_dialog(
                detail,
                [
                    "确认输入的链接包含有效的小说编号（novel/编号）或帖子编号（thread-编号 / tid=编号）。",
                    "如果该论坛帖子需要特定阅读权限/积分，请确认当前登录账号有权查看该帖。",
                ],
                log_paths=[log_path],
            ),
        )

    # 7. 文件权限 / 磁盘空间不足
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
                "无法写入目标文件（目标目录缺少权限，或同名 TXT/EPUB 正被其他软件占用）。",
                [
                    "将「保存位置」选在桌面或 D 盘等普通文件夹（避开 C:\\Program Files 等系统目录）。",
                    "若正在打开同名小说文件，请先关闭后重试。",
                ],
                detail=detail,
                log_paths=[log_path],
            ),
        )
    if "no space left" in raw_lower or "errno 28" in raw_lower or "not enough space" in raw_lower:
        return (
            "磁盘空间不足",
            "目标磁盘空间不足",
            _build_dialog(
                "目标保存目录所在磁盘剩余空间不足。",
                [
                    "清理磁盘空间，或将「保存位置」更换到剩余空间充足的磁盘后再试。",
                ],
                log_paths=[log_path],
            ),
        )

    # 8. 通用兜底
    return (
        "下载失败",
        detail[:40] if detail else "任务执行失败",
        _build_dialog(
            "执行过程中发生未预期的异常。",
            [
                "请重试一次；若问题持续，请将 downloader_data 目录下的 crawl_log.log 发给开发者排查。",
            ],
            detail=detail,
            log_paths=[log_path],
        ),
    )
