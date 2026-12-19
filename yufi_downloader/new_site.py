import logging
import mimetypes
import os
import random
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from time import sleep
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from .ui_bridge import update_status
from .utils import DownloadCancelledError, check_cancelled, clean_filename

logger = logging.getLogger(__name__)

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

def get_chapter_links(url):
    base_url = "https://www.yamibo.com"
    update_status("正在获取章节链接...")
    response = requests.get(url, headers=get_new_site_headers(), timeout=15)
    logger.info(f"新站目录页状态码：{response.status_code}")
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    chapters = []
    seen_urls = set()
    for link in soup.select("a[href^='/novel/view-chapter']"):
        chapter_url = urljoin(base_url, link["href"])
        if chapter_url in seen_urls:
            continue
        seen_urls.add(chapter_url)
        chapter_title = re.sub(r'\s+', ' ', link.get_text(" ", strip=True)).strip()
        chapters.append({
            "url": chapter_url,
            "title": chapter_title or f"章节{len(chapters) + 1}",
        })
    update_status(f"找到 {len(chapters)} 个章节")
    return chapters

def download_new_site_cover(url, save_dir, book_title):
    try:
        response = requests.get(url, headers=get_new_site_headers(), timeout=15)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        img = soup.select_one("div.col-md-3 img.img-responsive[src^='/covern/']") or soup.select_one("img.img-responsive[src*='/covern/']")
        if not img:
            return None

        cover_url = urljoin("https://www.yamibo.com", img.get("src", ""))
        image_response = requests.get(cover_url, headers=get_new_site_headers(referer=url), timeout=20)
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

def download_chapter(url, file_path, chapter_idx, total_chapters):
    try:
        update_status(f"正在下载第 {chapter_idx}/{total_chapters} 章")
        response = requests.get(url, headers=get_new_site_headers(referer="https://www.yamibo.com/"), timeout=15)
        if response.status_code == 200:
            soup = BeautifulSoup(response.text, "html.parser")
            title = soup.title.string
            panel_body = soup.find("div", class_="panel-body")
            if panel_body:
                breadcrumb = soup.find("ul", class_="breadcrumb")
                if breadcrumb:
                    li_tags = breadcrumb.find_all("li")
                    if len(li_tags) >= 4 and (a_tag := li_tags[3].find("a")):
                        file_path = os.path.join(os.path.dirname(file_path), f"{clean_filename(a_tag.text.strip())}.txt")
                if chapter_idx == 1 and os.path.exists(file_path):
                    os.remove(file_path)
                
                with open(file_path, "a", encoding="utf-8") as file:
                    file.write(title + "\n\n")
                    file.write(panel_body.get_text(separator="\n").strip() + "\n\n\n\n========================\n\n\n\n")
            update_status(f"第 {chapter_idx}/{total_chapters} 章下载完成")
            print(f"{title} 已保存")
            return file_path
    except Exception as e:
        update_status(f"第 {chapter_idx} 章下载失败: {e}", "red")
        print(f"下载章节失败: {e}")
    return None

def fetch_chapter_content(chapter, chapter_idx, total_chapters, retries=2, cancel_event=None):
    chapter_title = chapter.get("title") or f"章节{chapter_idx}"
    url = chapter["url"]

    for attempt in range(1, retries + 1):
        check_cancelled(cancel_event)
        try:
            sleep(random.uniform(0.2, 0.7))
            check_cancelled(cancel_event)
            response = requests.get(url, headers=get_new_site_headers(referer="https://www.yamibo.com/"), timeout=15)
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

            body_text = panel_body.get_text(separator="\n").strip()
            chapter_text = f"{chapter_title}\n\n{body_text}"
            logger.info(f"新站章节下载完成：{chapter_idx}/{total_chapters} {chapter_title}")
            return {
                "index": chapter_idx - 1,
                "title": chapter_title,
                "book_title": book_title,
                "text": chapter_text,
            }
        except DownloadCancelledError:
            raise
        except Exception as e:
            logger.warning(f"新站章节下载失败：{chapter_idx}/{total_chapters} {chapter_title} 第{attempt}次 err={e}")
            if attempt >= retries:
                return None
            sleep(0.5)

    return None

def fetch_chapters_concurrently(chapters, max_workers=4, cancel_event=None):
    results = []
    total = len(chapters)
    completed = 0
    update_status(f"当前进度 0/{total}")

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {
            executor.submit(fetch_chapter_content, chapter, idx + 1, total, 2, cancel_event): idx
            for idx, chapter in enumerate(chapters)
        }

        for future in as_completed(future_map):
            if cancel_event is not None and cancel_event.is_set():
                for pending in future_map:
                    pending.cancel()
                raise DownloadCancelledError("用户取消了下载")
            completed += 1
            update_status(f"当前进度 {completed}/{total}")
            result = future.result()
            if result:
                results.append(result)

    results.sort(key=lambda item: item["index"])
    return results
