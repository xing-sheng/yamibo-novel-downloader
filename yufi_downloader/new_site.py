import logging
import mimetypes
import os
import random
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from .text_cleaner import dedupe_chapter_title_and_body, extract_clean_html_text
from .ui_bridge import update_status
from .utils import DownloadCancelledError, check_cancelled, clean_filename

logger = logging.getLogger(__name__)
NEW_SITE_BASE_URL = "https://www.yamibo.com"

_thread_local = threading.local()


class NewSiteRateLimitedError(Exception):
    """新站返回 HTTP 405/429 触发防刷限流时抛出，避免继续高频请求延长冷却。"""


# 跨下载任务共享的 31 秒滑动窗口时间戳队列，留 15 次余量避免与内置浏览叠加撞上限流阈值
_GLOBAL_WINDOW_LOCK = threading.Lock()
_GLOBAL_REQ_TIMESTAMPS = deque()
_WINDOW_SECONDS = 31.0
_WINDOW_MAX_REQUESTS = 70

# 从内置 WebView2 同步的新站正常会话 Cookie（内存共享，不落盘明文密码）
_NEW_SITE_COOKIES_LOCK = threading.Lock()
_NEW_SITE_COOKIES = {}
_NEW_SITE_COOKIES_VERSION = 0


def update_new_site_cookies(cookie_map):
    """更新从内置浏览器同步过来的 www.yamibo.com 会话 Cookie。"""
    global _NEW_SITE_COOKIES, _NEW_SITE_COOKIES_VERSION
    if not isinstance(cookie_map, dict):
        return False
    cleaned = {
        str(k).strip(): str(v)
        for k, v in cookie_map.items()
        if str(k or "").strip()
    }
    if not cleaned:
        return False
    with _NEW_SITE_COOKIES_LOCK:
        if cleaned == _NEW_SITE_COOKIES:
            return False
        _NEW_SITE_COOKIES = cleaned
        _NEW_SITE_COOKIES_VERSION += 1
        return True


def get_new_site_cookies():
    with _NEW_SITE_COOKIES_LOCK:
        return dict(_NEW_SITE_COOKIES)


def _acquire_global_window_slot(cancel_event=None):
    """让目录页、封面页等单次请求也计入同一个 31 秒全局滑动窗口。"""
    while True:
        check_cancelled(cancel_event)
        wait_s = 0.0
        with _GLOBAL_WINDOW_LOCK:
            now = time.monotonic()
            cutoff = now - _WINDOW_SECONDS
            while _GLOBAL_REQ_TIMESTAMPS and _GLOBAL_REQ_TIMESTAMPS[0] <= cutoff:
                _GLOBAL_REQ_TIMESTAMPS.popleft()
            if len(_GLOBAL_REQ_TIMESTAMPS) >= _WINDOW_MAX_REQUESTS:
                wait_s = (_GLOBAL_REQ_TIMESTAMPS[0] + _WINDOW_SECONDS) - now + 0.05
            else:
                _GLOBAL_REQ_TIMESTAMPS.append(now)
                return
        time.sleep(min(0.2, max(0.02, wait_s)))


def _format_rate_limit_diag(response):
    """提取 405/429 响应头与简短正文摘要，便于排查是哪一层限流规则触发。"""
    parts = [f"status={response.status_code}"]
    for key in ("Server", "Via", "X-Cache", "EagleId", "CF-Ray", "Retry-After", "Content-Type"):
        val = (response.headers.get(key) or "").strip()
        if val:
            parts.append(f"{key}={val}")
    try:
        snippet = re.sub(r"\s+", " ", (response.text or "")).strip()
        if len(snippet) > 180:
            snippet = snippet[:180] + "..."
        if snippet:
            parts.append(f"body={snippet}")
    except Exception:
        pass
    return " | ".join(parts)


class _GlobalRateLimiter:
    """跨线程全局平滑限速器 + 31秒滑动窗口保护 + 405/429 自适应冷却熔断器。"""

    def __init__(self, min_interval=0.16, max_interval=0.23, max_rate_limit_hits=4):
        self._lock = threading.Lock()
        self._min_interval = float(min_interval)
        self._max_interval = float(max_interval)
        self._next_allowed = 0.0
        self._rate_limit_hits = 0
        self._max_rate_limit_hits = int(max_rate_limit_hits)
        self._tripped = False

    @property
    def tripped(self):
        with self._lock:
            return self._tripped

    def wait(self, cancel_event=None):
        while True:
            check_cancelled(cancel_event)
            wait_s = 0.0
            with self._lock:
                if self._tripped:
                    raise NewSiteRateLimitedError(
                        "新站触发了访问频率限制（HTTP 405/429），已自动停止请求以防延长冷却。"
                    )
                now = time.monotonic()
                if now < self._next_allowed:
                    wait_s = self._next_allowed - now
                else:
                    with _GLOBAL_WINDOW_LOCK:
                        cutoff = now - _WINDOW_SECONDS
                        while _GLOBAL_REQ_TIMESTAMPS and _GLOBAL_REQ_TIMESTAMPS[0] <= cutoff:
                            _GLOBAL_REQ_TIMESTAMPS.popleft()
                        if len(_GLOBAL_REQ_TIMESTAMPS) >= _WINDOW_MAX_REQUESTS:
                            wait_s = (_GLOBAL_REQ_TIMESTAMPS[0] + _WINDOW_SECONDS) - now + 0.05
                        else:
                            _GLOBAL_REQ_TIMESTAMPS.append(now)
                            gap = random.uniform(self._min_interval, self._max_interval)
                            self._next_allowed = now + gap
                            return
            time.sleep(min(0.2, max(0.02, wait_s)))

    def on_success(self):
        with self._lock:
            if self._rate_limit_hits > 0:
                self._rate_limit_hits = max(0, self._rate_limit_hits - 1)

    def on_rate_limited(self, status_code=405):
        """记录一次 405/429，立刻让全部线程暂停冷却并拉长间隔；连续触发则熔断中止。"""
        with self._lock:
            self._rate_limit_hits += 1
            hits = self._rate_limit_hits
            if hits >= self._max_rate_limit_hits:
                self._tripped = True
                return True, 0.0
            # 自适应放慢节奏，并让全部线程立刻冷却
            self._min_interval = min(1.8, self._min_interval * 1.45)
            self._max_interval = min(2.4, self._max_interval * 1.45)
            cooldown = 5.0 if hits == 1 else (10.0 if hits == 2 else 18.0)
            target = time.monotonic() + cooldown
            if target > self._next_allowed:
                self._next_allowed = target
            return False, cooldown


def _interruptible_sleep(seconds, cancel_event=None):
    end = time.monotonic() + max(0.0, float(seconds))
    while True:
        check_cancelled(cancel_event)
        rem = end - time.monotonic()
        if rem <= 0:
            break
        time.sleep(min(0.2, rem))


def get_new_site_headers(referer=None):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Connection": "keep-alive",
    }
    if referer:
        headers["Referer"] = referer
    return headers


def _get_thread_session():
    sess = getattr(_thread_local, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update(get_new_site_headers())
        _thread_local.session = sess
        _thread_local.cookie_version = -1

    with _NEW_SITE_COOKIES_LOCK:
        cur_ver = _NEW_SITE_COOKIES_VERSION
        cur_cookies = dict(_NEW_SITE_COOKIES) if cur_ver != getattr(_thread_local, "cookie_version", -1) else None

    if cur_cookies is not None:
        for name, val in cur_cookies.items():
            sess.cookies.set(name, val, domain="www.yamibo.com", path="/")
        _thread_local.cookie_version = cur_ver
    return sess


def _extract_new_site_book_title(soup):
    h3 = soup.select_one("h3.col-md-12")
    if h3 and h3.get_text(strip=True):
        return re.sub(r"\s+", " ", h3.get_text(" ", strip=True)).strip()
    if soup.title and soup.title.string:
        raw = soup.title.string.strip()
        raw = re.sub(r"\s*[-–—|]\s*百合会.*$", "", raw).strip()
        if raw:
            return raw
    return ""


def _extract_new_site_author(soup):
    for h3 in soup.find_all("h3", class_="panel-title"):
        if h3.get_text(strip=True) == "作者":
            panel = h3.find_parent("div", class_="panel")
            if panel:
                h5 = panel.select_one("div.panel-body h5")
                if h5 and h5.get_text(strip=True):
                    return re.sub(r"\s+", " ", h5.get_text(" ", strip=True)).strip()
    return ""


def _extract_new_site_cover_url(soup):
    img = (
        soup.select_one("div.col-md-3 img.img-responsive[src^='/covern/']")
        or soup.select_one("img.img-responsive[src*='/covern/']")
    )
    if not img:
        return ""
    src = (img.get("src") or "").strip()
    return urljoin(NEW_SITE_BASE_URL, src) if src else ""


def get_novel_index_info(url, cancel_event=None):
    """单次请求新站目录页，同时提取书名、作者、封面地址与章节列表。"""
    update_status("正在获取小说信息与章节链接...")
    _acquire_global_window_slot(cancel_event=cancel_event)
    session = _get_thread_session()
    response = session.get(url, headers=get_new_site_headers(referer="https://www.yamibo.com/site/novel"), timeout=15)
    logger.info(f"新站目录页状态码：{response.status_code}")
    if response.status_code in (405, 429):
        logger.warning(f"新站目录页限流响应详情：{_format_rate_limit_diag(response)}")
        raise NewSiteRateLimitedError(
            f"新站目录页返回 HTTP {response.status_code}（触发访问频率限制），请等待 2～5 分钟后再试。"
        )
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")

    book_title = _extract_new_site_book_title(soup)
    author = _extract_new_site_author(soup)
    cover_url = _extract_new_site_cover_url(soup)

    chapters = []
    seen_urls = set()
    for link in soup.select("a[href^='/novel/view-chapter']"):
        chapter_url = urljoin(NEW_SITE_BASE_URL, link["href"])
        if chapter_url in seen_urls:
            continue
        seen_urls.add(chapter_url)
        chapter_title = re.sub(r"\s+", " ", link.get_text(" ", strip=True)).strip()
        chapters.append({
            "url": chapter_url,
            "title": chapter_title or f"章节{len(chapters) + 1}",
        })

    logger.info(f"新站解析成功：《{book_title or '未命名'}》 作者：{author or '未知'} 共 {len(chapters)} 章")
    update_status(f"找到 {len(chapters)} 个章节")
    return {
        "book_title": book_title,
        "author": author,
        "cover_url": cover_url,
        "chapters": chapters,
    }


def get_chapter_links(url):
    return get_novel_index_info(url)["chapters"]


def download_cover_from_url(cover_url, referer_url, save_dir, book_title, cancel_event=None):
    if not cover_url:
        return None
    try:
        _acquire_global_window_slot(cancel_event=cancel_event)
        session = _get_thread_session()
        image_response = session.get(
            cover_url,
            headers=get_new_site_headers(referer=referer_url or NEW_SITE_BASE_URL),
            timeout=20,
        )
        if image_response.status_code in (405, 429):
            logger.warning(f"新站封面限流响应详情：{_format_rate_limit_diag(image_response)}")
        image_response.raise_for_status()

        content_type = image_response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        ext = mimetypes.guess_extension(content_type) if content_type else None
        if not ext:
            ext = os.path.splitext(cover_url.split("?", 1)[0])[1] or ".jpg"
        if ext == ".jpe":
            ext = ".jpg"

        cover_dir = os.path.join(save_dir, "_epub_covers")
        os.makedirs(cover_dir, exist_ok=True)
        cover_path = os.path.join(cover_dir, f"{clean_filename(book_title)}_cover{ext}")
        with open(cover_path, "wb") as f:
            f.write(image_response.content)
        logger.info(f"已下载新站EPUB封面：{cover_path}")
        return cover_path
    except Exception as e:
        logger.warning(f"新站封面下载失败，继续生成无封面EPUB：{e}")
        return None


def download_new_site_cover(url, save_dir, book_title):
    try:
        info = get_novel_index_info(url)
        return download_cover_from_url(info.get("cover_url", ""), url, save_dir, book_title)
    except Exception as e:
        logger.warning(f"新站封面下载失败，继续生成无封面EPUB：{e}")
        return None


def fetch_chapter_content(
    chapter,
    chapter_idx,
    total_chapters,
    retries=3,
    cancel_event=None,
    rate_limiter=None,
    referer_url=None,
):
    chapter_title = chapter.get("title") or f"章节{chapter_idx}"
    url = chapter["url"]
    backoff_delays = (1.2, 2.5)
    effective_referer = (referer_url or "").strip() or "https://www.yamibo.com/"

    for attempt in range(1, retries + 1):
        check_cancelled(cancel_event)
        if rate_limiter is not None:
            rate_limiter.wait(cancel_event=cancel_event)
        else:
            _interruptible_sleep(random.uniform(0.45, 0.75), cancel_event=cancel_event)
        check_cancelled(cancel_event)

        try:
            session = _get_thread_session()
            req_headers = get_new_site_headers(referer=effective_referer)
            if attempt > 1:
                req_headers["Connection"] = "close"
            response = session.get(url, headers=req_headers, timeout=(10, 20))
            if response.status_code in (405, 429):
                logger.warning(
                    f"新站触发限流 HTTP {response.status_code}：{chapter_idx}/{total_chapters} {chapter_title} 第{attempt}/{retries}次 | {_format_rate_limit_diag(response)}"
                )
                if rate_limiter is not None:
                    tripped, cooldown = rate_limiter.on_rate_limited(response.status_code)
                    if tripped:
                        raise NewSiteRateLimitedError(
                            f"新站连续返回 HTTP {response.status_code}（触发访问频率限制），已自动停止请求以防延长冷却。"
                        )
                    update_status(f"新站触发限流，暂停 {int(cooldown)} 秒后降速继续...", "orange")
                    _interruptible_sleep(cooldown, cancel_event=cancel_event)
                    continue
                raise NewSiteRateLimitedError(
                    f"新站返回 HTTP {response.status_code}（触发访问频率限制），请稍后再试。"
                )

            response.raise_for_status()
            if rate_limiter is not None:
                rate_limiter.on_success()

            soup = BeautifulSoup(response.text, "html.parser")

            book_title = ""
            breadcrumb = soup.find("ul", class_="breadcrumb")
            if breadcrumb:
                li_tags = breadcrumb.find_all("li")
                if len(li_tags) >= 4 and (a_tag := li_tags[3].find("a")):
                    book_title = a_tag.text.strip()

            panel_body = soup.find("div", class_="panel-body")
            if not panel_body:
                raise Exception("未找到章节正文")

            raw_body = extract_clean_html_text(panel_body)
            final_title, final_body = dedupe_chapter_title_and_body(chapter_title, raw_body)
            logger.info(f"新站章节下载完成：{chapter_idx}/{total_chapters} {final_title}")
            return {
                "index": chapter_idx - 1,
                "url": url,
                "title": final_title,
                "book_title": book_title,
                "body": final_body,
                "images": [],
            }
        except (DownloadCancelledError, NewSiteRateLimitedError):
            raise
        except Exception as e:
            logger.warning(f"新站章节下载失败：{chapter_idx}/{total_chapters} {chapter_title} 第{attempt}/{retries}次 err={e}")
            if attempt >= retries:
                return None
            delay = backoff_delays[min(attempt - 1, len(backoff_delays) - 1)]
            _interruptible_sleep(delay, cancel_event=cancel_event)

    return None


def fetch_chapters_concurrently(chapters, max_workers=3, cancel_event=None, referer_url=None):
    """全局平滑限速并发抓取新站章节（约 2.9 次/秒 + 70次/31秒滑动窗口 + 405/429 熔断保护），返回 (成功章节列表, 失败章节列表)。"""
    results = []
    failed = []
    total = len(chapters)
    completed = 0
    # 取消短书高速爆发通道，所有章节数统一走约 2.9 次/秒平滑节拍，并受 70次/31秒全局窗口约束
    limiter = _GlobalRateLimiter(min_interval=0.30, max_interval=0.38, max_rate_limit_hits=4)

    update_status(f"当前进度 0/{total}")
    rate_limit_err = None

    with ThreadPoolExecutor(max_workers=max(1, int(max_workers or 3))) as executor:
        future_map = {
            executor.submit(
                fetch_chapter_content,
                chapter,
                idx + 1,
                total,
                3,
                cancel_event,
                limiter,
                referer_url,
            ): (idx, chapter)
            for idx, chapter in enumerate(chapters)
        }

        for future in as_completed(future_map):
            if cancel_event is not None and cancel_event.is_set():
                for pending in future_map:
                    pending.cancel()
                raise DownloadCancelledError("用户取消了下载")
            idx, chapter = future_map[future]
            try:
                result = future.result()
            except NewSiteRateLimitedError as rl_err:
                rate_limit_err = rl_err
                for pending in future_map:
                    pending.cancel()
                break
            except DownloadCancelledError:
                for pending in future_map:
                    pending.cancel()
                raise

            completed += 1
            update_status(f"当前进度 {completed}/{total}")
            if result:
                results.append(result)
            else:
                failed.append({
                    "index": idx + 1,
                    "title": chapter.get("title") or f"章节{idx + 1}",
                    "url": chapter.get("url", ""),
                })

    if rate_limit_err is not None:
        raise rate_limit_err

    results.sort(key=lambda item: item["index"])
    failed.sort(key=lambda item: item["index"])
    return results, failed
