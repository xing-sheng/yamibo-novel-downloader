import logging
import mimetypes
import os
import random
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from time import sleep
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from .text_cleaner import dedupe_chapter_title_and_body, extract_clean_html_text
from .ui_bridge import update_status
from .utils import DownloadCancelledError, check_cancelled, clean_filename

logger = logging.getLogger(__name__)
NEW_SITE_BASE_URL = "https://www.yamibo.com"

_thread_local = threading.local()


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


def get_novel_index_info(url):
    """单次请求新站目录页，同时提取书名、作者、封面地址与章节列表。"""
    update_status("正在获取小说信息与章节链接...")
    session = _get_thread_session()
    response = session.get(url, headers=get_new_site_headers(), timeout=15)
    logger.info(f"新站目录页状态码：{response.status_code}")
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


def download_cover_from_url(cover_url, referer_url, save_dir, book_title):
    if not cover_url:
        return None
    try:
        session = _get_thread_session()
        image_response = session.get(
            cover_url,
            headers=get_new_site_headers(referer=referer_url or NEW_SITE_BASE_URL),
            timeout=20,
        )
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


def fetch_chapter_content(chapter, chapter_idx, total_chapters, retries=3, cancel_event=None):
    chapter_title = chapter.get("title") or f"章节{chapter_idx}"
    url = chapter["url"]
    backoff_delays = (0.8, 1.8)

    for attempt in range(1, retries + 1):
        check_cancelled(cancel_event)
        try:
            sleep(random.uniform(0.15, 0.5))
            check_cancelled(cancel_event)
            session = _get_thread_session()
            req_headers = get_new_site_headers(referer="https://www.yamibo.com/")
            if attempt > 1:
                req_headers["Connection"] = "close"
            response = session.get(url, headers=req_headers, timeout=(10, 20))
            response.raise_for_status()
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
                "title": final_title,
                "book_title": book_title,
                "body": final_body,
                "images": [],
            }
        except DownloadCancelledError:
            raise
        except Exception as e:
            logger.warning(f"新站章节下载失败：{chapter_idx}/{total_chapters} {chapter_title} 第{attempt}/{retries}次 err={e}")
            if attempt >= retries:
                return None
            delay = backoff_delays[min(attempt - 1, len(backoff_delays) - 1)]
            sleep(delay)

    return None


def fetch_chapters_concurrently(chapters, max_workers=4, cancel_event=None):
    """并发抓取新站章节，返回 (成功章节列表, 失败章节列表)，不再静默丢章。"""
    results = []
    failed = []
    total = len(chapters)
    completed = 0
    update_status(f"当前进度 0/{total}")

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {
            executor.submit(fetch_chapter_content, chapter, idx + 1, total, 3, cancel_event): (idx, chapter)
            for idx, chapter in enumerate(chapters)
        }

        for future in as_completed(future_map):
            if cancel_event is not None and cancel_event.is_set():
                for pending in future_map:
                    pending.cancel()
                raise DownloadCancelledError("用户取消了下载")
            idx, chapter = future_map[future]
            completed += 1
            update_status(f"当前进度 {completed}/{total}")
            result = future.result()
            if result:
                results.append(result)
            else:
                failed.append({
                    "index": idx + 1,
                    "title": chapter.get("title") or f"章节{idx + 1}",
                    "url": chapter.get("url", ""),
                })

    results.sort(key=lambda item: item["index"])
    failed.sort(key=lambda item: item["index"])
    return results, failed
