import json
import logging
import os
import re
import sys
import threading
import time
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from .ui_bridge import update_status

logger = logging.getLogger(__name__)

FORUM_BASE_URL = "https://bbs.yamibo.com/"
FORUM_HOME_URL = "https://bbs.yamibo.com/forum.php"
FORUM_LOGIN_URL = "https://bbs.yamibo.com/member.php?mod=logging&action=login"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

LOGIN_REQUIRED_MARKERS = (
    "您尚未登录",
    "尚未登录",
    "请先登录",
    "抱歉，您尚未登录",
)


class ForumLoginRequiredError(Exception):
    """需要通过内置网页完成登录（例如触发验证码、安全验证或未填写账号密码）。"""


_cookie_store_lock = threading.Lock()


def get_cookie_file_path():
    app_dir = os.path.dirname(sys.executable) if hasattr(sys, "_MEIPASS") else os.getcwd()
    return os.path.join(app_dir, "forum_cookies.json")


def _load_cookie_store_unlocked():
    path = get_cookie_file_path()
    default_store = {"version": 2, "active_username": "", "accounts": {}, "pending_cookies": {}}
    if not os.path.isfile(path):
        return default_store
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return default_store
        # 兼容 v2 多账号格式
        if isinstance(data.get("accounts"), dict):
            accounts = {}
            for uname, entry in data["accounts"].items():
                if not isinstance(entry, dict):
                    continue
                cmap = entry.get("cookies")
                if isinstance(cmap, dict) and has_auth_cookie(cmap):
                    key = str(entry.get("username") or uname).strip()
                    if key:
                        accounts[key] = {
                            "username": key,
                            "cookies": dict(cmap),
                            "updated_at": float(entry.get("updated_at") or 0.0),
                        }
            active = str(data.get("active_username") or "").strip()
            if active and active not in accounts:
                active = ""
            pending = data.get("pending_cookies") if isinstance(data.get("pending_cookies"), dict) else {}
            return {
                "version": 2,
                "active_username": active,
                "accounts": accounts,
                "pending_cookies": pending,
            }
        # 兼容旧版 v1 单账号格式 {"username": "...", "cookies": {...}}
        old_cookies = data.get("cookies")
        old_user = str(data.get("username") or "").strip()
        if isinstance(old_cookies, dict) and has_auth_cookie(old_cookies):
            if old_user:
                return {
                    "version": 2,
                    "active_username": old_user,
                    "accounts": {
                        old_user: {
                            "username": old_user,
                            "cookies": dict(old_cookies),
                            "updated_at": time.time(),
                        }
                    },
                    "pending_cookies": {},
                }
            return {
                "version": 2,
                "active_username": "",
                "accounts": {},
                "pending_cookies": dict(old_cookies),
            }
    except (json.JSONDecodeError, OSError) as e:
        logger.warning(f"读取本地论坛 Cookie 失败：{e}")
    return default_store


def _save_cookie_store_unlocked(store):
    path = get_cookie_file_path()
    payload = {
        "version": 2,
        "active_username": store.get("active_username") or "",
        "accounts": store.get("accounts") or {},
    }
    if store.get("pending_cookies"):
        payload["pending_cookies"] = store["pending_cookies"]
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except OSError as e:
        logger.warning(f"保存论坛 Cookie 失败：{e}")


def create_forum_session(cookie_map_override=None):
    session = requests.Session()
    session.headers.update(DEFAULT_HEADERS)
    if cookie_map_override is not None:
        for name, value in (cookie_map_override or {}).items():
            session.cookies.set(name, str(value), domain="bbs.yamibo.com", path="/")
    else:
        load_saved_cookies(session)
    return session


def _extract_cookie_dict(session):
    cookies = {}
    for cookie in session.cookies:
        if not cookie.domain or "yamibo.com" in cookie.domain:
            cookies[cookie.name] = cookie.value
    return cookies


def has_auth_cookie(cookie_map):
    return any(
        name.endswith("_auth") and bool(val) and str(val).lower() != "deleted"
        for name, val in (cookie_map or {}).items()
    )


def save_cookie_dict(cookie_map, username=""):
    if not cookie_map:
        return
    uname = (username or "").strip()
    with _cookie_store_lock:
        store = _load_cookie_store_unlocked()
        if uname:
            store["accounts"][uname] = {
                "username": uname,
                "cookies": dict(cookie_map),
                "updated_at": time.time(),
            }
            store["active_username"] = uname
            store["pending_cookies"] = {}
        else:
            store["pending_cookies"] = dict(cookie_map)
        _save_cookie_store_unlocked(store)


def save_session_cookies(session, username=""):
    save_cookie_dict(_extract_cookie_dict(session), username=username)


def load_saved_cookies(session):
    with _cookie_store_lock:
        store = _load_cookie_store_unlocked()
        cookie_map = {}
        if store.get("pending_cookies") and has_auth_cookie(store["pending_cookies"]):
            cookie_map = dict(store["pending_cookies"])
        else:
            active = store.get("active_username") or ""
            if active and active in store["accounts"]:
                cookie_map = dict(store["accounts"][active].get("cookies") or {})
    if cookie_map:
        for name, value in cookie_map.items():
            session.cookies.set(name, str(value), domain="bbs.yamibo.com", path="/")
    return cookie_map


def list_saved_accounts():
    with _cookie_store_lock:
        store = _load_cookie_store_unlocked()
        active = store.get("active_username") or ""
        items = []
        for uname, entry in store["accounts"].items():
            items.append({
                "username": uname,
                "updated_at": float(entry.get("updated_at") or 0.0),
                "is_active": uname == active,
            })
    items.sort(key=lambda x: (0 if x["is_active"] else 1, -x["updated_at"], x["username"].lower()))
    return items


def get_account_cookies(username):
    uname = (username or "").strip()
    if not uname:
        return {}
    with _cookie_store_lock:
        store = _load_cookie_store_unlocked()
        entry = store["accounts"].get(uname)
        return dict(entry.get("cookies") or {}) if entry else {}


def activate_saved_account(username):
    uname = (username or "").strip()
    with _cookie_store_lock:
        store = _load_cookie_store_unlocked()
        if uname not in store["accounts"]:
            return {}
        store["active_username"] = uname
        store["accounts"][uname]["updated_at"] = time.time()
        store["pending_cookies"] = {}
        _save_cookie_store_unlocked(store)
        return dict(store["accounts"][uname].get("cookies") or {})


def deactivate_current_account():
    """退出当前登录态，但保留已保存的多账号 Cookie 供下次一键切回。"""
    with _cookie_store_lock:
        store = _load_cookie_store_unlocked()
        store["active_username"] = ""
        store["pending_cookies"] = {}
        _save_cookie_store_unlocked(store)


def remove_saved_account(username):
    uname = (username or "").strip()
    if not uname:
        return False
    with _cookie_store_lock:
        store = _load_cookie_store_unlocked()
        existed = uname in store["accounts"]
        if existed:
            del store["accounts"][uname]
        if store.get("active_username") == uname:
            store["active_username"] = ""
        store["pending_cookies"] = {}
        _save_cookie_store_unlocked(store)
        return existed


def clear_saved_cookies():
    """仅退出当前活跃账号（保留多账号记录；兼容旧调用）。"""
    deactivate_current_account()


def get_saved_cookie_username():
    with _cookie_store_lock:
        store = _load_cookie_store_unlocked()
        active = store.get("active_username") or ""
        if active and active in store["accounts"]:
            return active
    return ""


def page_requires_login(html_text):
    if not html_text:
        return True
    return any(marker in html_text for marker in LOGIN_REQUIRED_MARKERS)


def extract_logged_in_username(html_text):
    if not html_text:
        return ""
    soup = BeautifulSoup(html_text, "html.parser")
    # Discuz 常见已登录用户名节点
    for selector in (
        "strong.vwmy a",
        "a[title='访问我的空间']",
        "a[href*='space-uid-']",
        "a[href*='home.php?mod=space&uid=']",
    ):
        el = soup.select_one(selector)
        if el:
            name = el.get_text(strip=True)
            if name and name not in ("登录", "注册"):
                return name
    return ""


def check_forum_session(session):
    """验证当前 requests.Session 是否已有效登录百合会论坛，返回 (logged_in, username)。"""
    cookies = _extract_cookie_dict(session)
    if not has_auth_cookie(cookies):
        return False, ""
    try:
        resp = session.get(FORUM_HOME_URL, timeout=15)
        resp.raise_for_status()
        html_text = resp.text
        if page_requires_login(html_text):
            return False, ""
        has_logout = "action=logout" in html_text or "mod=space" in html_text
        if has_logout and has_auth_cookie(_extract_cookie_dict(session)):
            name = extract_logged_in_username(html_text)
            save_session_cookies(session, username=name)
            return True, name
    except Exception as e:
        logger.warning(f"校验论坛登录态失败：{e}")
    return False, ""


def login_forum_http(session, username, password):
    """通过标准 Discuz HTTP 表单静默登录（无需弹出浏览器或驱动）。"""
    update_status("正在登录百合会论坛...")
    resp = session.get(FORUM_LOGIN_URL, timeout=15)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    form = soup.find("form", attrs={"name": "login"})
    if not form:
        # 可能已经处于登录态
        ok, logged_user = check_forum_session(session)
        if ok:
            return logged_user
        raise ForumLoginRequiredError("未能找到标准登录表单，请使用「内置网页登录」完成登录。")

    if "seccode" in str(form).lower() or "captcha" in str(form).lower():
        raise ForumLoginRequiredError("论坛本次登录需要输入验证码，已为您切换至内置网页登录。")

    action = form.get("action") or "member.php?mod=logging&action=login&loginsubmit=yes"
    post_url = urljoin(FORUM_BASE_URL, action)
    formhash_input = form.find("input", attrs={"name": "formhash"})
    referer_input = form.find("input", attrs={"name": "referer"})

    payload = {
        "formhash": formhash_input.get("value", "") if formhash_input else "",
        "referer": referer_input.get("value", FORUM_HOME_URL) if referer_input else FORUM_HOME_URL,
        "username": username,
        "password": password,
        "questionid": "0",
        "answer": "",
        "cookietime": "2592000",
        "loginsubmit": "true",
    }

    post_resp = session.post(
        post_url,
        data=payload,
        headers={"Referer": FORUM_LOGIN_URL},
        timeout=20,
        allow_redirects=True,
    )
    post_resp.raise_for_status()
    result_text = post_resp.text

    # 检查明确的 Discuz 登录报错
    err_match = re.search(r"<div[^>]*id=['\"]messagetext['\"][^>]*>(.*?)</div>", result_text, re.DOTALL | re.IGNORECASE)
    err_plain = ""
    if err_match:
        err_plain = BeautifulSoup(err_match.group(1), "html.parser").get_text(" ", strip=True)

    if any(k in result_text for k in ("登录失败", "密码错误", "您还可以尝试", "账号不存在", "安全提问")):
        msg = err_plain or "账号或密码错误，请核对后重试。"
        raise Exception(f"论坛登录失败：{msg}")

    if any(k in result_text.lower() for k in ("seccode", "captcha")) or "验证码" in result_text:
        raise ForumLoginRequiredError("论坛登录触发了验证码，请使用内置网页完成登录。")

    ok, logged_user = check_forum_session(session)
    if ok:
        save_session_cookies(session, username=logged_user or username)
        logger.info(f"论坛 HTTP 静默登录成功：{logged_user or username}")
        return logged_user or username

    raise ForumLoginRequiredError(
        f"自动登录未能确认登录态（{err_plain or '可能需要人工验证'}），请使用内置网页登录。"
    )


def extract_cookies_from_webview(window):
    """从 pywebview 内置 Edge WebView2 窗口提取全部 Cookie（含 HttpOnly 认证 Cookie）。"""
    cookie_map = {}
    if window is None:
        return cookie_map
    try:
        raw_cookies = window.get_cookies() or []
        for item in raw_cookies:
            for name, morsel in item.items():
                cookie_map[name] = morsel.value
    except Exception as e:
        logger.debug(f"读取 WebView2 Cookie 失败：{e}")
    return cookie_map
