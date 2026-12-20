import hashlib
import json
import logging
import mimetypes
import os
import random
import re
import sys
import time
import traceback
from time import sleep
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .epub_builder import build_epub
from .error_messages import format_user_error
from .library import load_local_book_chapters
from .login import (
    FORUM_BASE_URL,
    ForumLoginRequiredError,
    check_forum_session,
    create_forum_session,
    page_requires_login,
)
from .text_cleaner import (
    CHAPTER_TITLE_HINT_RE,
    dedupe_chapter_title_and_body,
    extract_clean_html_text,
    format_novel_txt,
    infer_post_title_and_body,
    strip_forum_post_noise,
)
from .ui_bridge import notify_login_state, show_error, update_status
from .utils import DownloadCancelledError, check_cancelled, clean_filename, cleanup_epub_temp_dirs, get_data_file_path

logger = logging.getLogger(__name__)


def _interruptible_sleep(seconds, cancel_event=None):
    end = time.time() + max(0.0, float(seconds))
    while True:
        check_cancelled(cancel_event)
        rem = end - time.time()
        if rem <= 0:
            break
        sleep(min(0.2, rem))


def _fetch_forum_soup(session, url, referer=FORUM_BASE_URL, retries=3, cancel_event=None, label="页面"):
    last_err = None
    backoff_delays = (1.2, 2.5)
    for attempt in range(1, retries + 1):
        check_cancelled(cancel_event)
        t0 = time.time()
        req_headers = {"Referer": referer}
        if attempt > 1:
            # 重试时强制走全新连接，避免复用被论坛边缘节点半断开或限速的旧长连接
            req_headers["Connection"] = "close"
        try:
            resp = session.get(
                url,
                headers=req_headers,
                timeout=(12, 30),
                allow_redirects=True,
            )
            elapsed = time.time() - t0
            logger.info(f"获取{label}成功：HTTP {resp.status_code} ({elapsed:.2f}s)")
            resp.raise_for_status()
            if page_requires_login(resp.text):
                raise ForumLoginRequiredError("论坛登录态已失效，请在内置网页重新登录。")
            return BeautifulSoup(resp.text, "html.parser"), resp.url
        except (ForumLoginRequiredError, DownloadCancelledError):
            raise
        except Exception as e:
            last_err = e
            elapsed = time.time() - t0
            logger.warning(f"获取{label}第 {attempt}/{retries} 次失败 ({elapsed:.2f}s)：{e}")
            try:
                # 清理连接池中的残余连接（不影响 session.cookies 与 headers）
                session.close()
            except Exception:
                pass
            if attempt < retries:
                delay = backoff_delays[min(attempt - 1, len(backoff_delays) - 1)]
                update_status(f"论坛响应超时，{delay:.1f}s 后重试{label} ({attempt + 1}/{retries})...", "orange")
                _interruptible_sleep(delay, cancel_event=cancel_event)
    raise last_err


def _pick_image_url(img_tag):
    """按优先级从 Discuz img 标签提取真实原图地址（过滤占位图与表情图）。"""
    for attr in ("zoomfile", "file", "data-original", "src"):
        val = (img_tag.get(attr) or "").strip()
        if not val or val.startswith("javascript:"):
            continue
        low = val.lower()
        if any(skip in low for skip in ("none.gif", "static/image/smiley", "static/image/common/back.gif")):
            continue
        return urljoin(FORUM_BASE_URL, val)
    return ""


def _download_forum_image(session, img_url, referer, dest_dir, filename_stem, log_label):
    if not img_url:
        return None
    try:
        resp = session.get(img_url, headers={"Referer": referer}, timeout=25)
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if not resp.content or len(resp.content) < 100:
            return None
        if content_type and not content_type.startswith("image/") and "octet-stream" not in content_type:
            logger.warning(f"跳过非图片响应（{log_label}）：{content_type} {img_url}")
            return None

        ext = mimetypes.guess_extension(content_type) if content_type.startswith("image/") else None
        if not ext:
            ext = os.path.splitext(img_url.split("?", 1)[0])[1].lower() or ".jpg"
        if ext == ".jpe":
            ext = ".jpg"

        os.makedirs(dest_dir, exist_ok=True)
        image_path = os.path.join(dest_dir, f"{filename_stem}{ext}")
        with open(image_path, "wb") as f:
            f.write(resp.content)
        logger.info(f"已下载{log_label}：{image_path} ({len(resp.content)} bytes)")
        return image_path
    except Exception as e:
        logger.warning(f"下载{log_label}失败：{img_url} err={e}")
        return None


def extract_novel_posts(soup, author_name, skip_flag):
    """提取作者全部楼层正文为结构化章节列表，安全过滤引用块与点评区，保留内联文本连贯性。"""
    posts = []
    for post in soup.find_all("tr"):
        auth_el = post.find("a", class_="xw1")
        if not auth_el or auth_el.text.strip() != author_name:
            continue

        content_td = post.find("td", class_="t_f")
        if not content_td:
            continue

        pid = (content_td.get("id") or "").replace("postmessage_", "").strip()
        h2_el = post.find("h2")
        h2_text = h2_el.get_text(" ", strip=True) if h2_el else ""

        strip_forum_post_noise(content_td, strip_toc_links=bool(skip_flag))
        post_content = extract_clean_html_text(content_td, stop_on_cm=True)
        if not post_content:
            continue

        ch_title, ch_body = infer_post_title_and_body(h2_text, post_content)
        if ch_title or ch_body:
            posts.append({
                "pid": pid,
                "title": ch_title,
                "body": ch_body,
                "images": [],
            })

    return posts


def extract_novel_content(soup, author_name, skip_flag):
    """兼容旧调用：返回按章节分隔符拼接的文本。"""
    posts = extract_novel_posts(soup, author_name, skip_flag)
    return format_novel_txt("", "", posts)


def normalize_chapter_title(text):
    return re.sub(r"\s+", " ", text or "").strip()


SHORTCUT_TITLE_RE = re.compile(r"(最新|跳转|直达|电梯|传送门|点这里|点此)", re.IGNORECASE)


def _dedupe_toc_items(raw_items):
    """智能去重：同一 pid 重复出现时，丢弃「最新一话跳转」类快捷入口，保留真正章节位置。"""
    if not raw_items:
        return []
    indices_by_pid = {}
    for idx, item in enumerate(raw_items):
        indices_by_pid.setdefault(item["pid"], []).append(idx)

    keep_indices = set()
    for pid, idxs in indices_by_pid.items():
        if len(idxs) == 1:
            keep_indices.add(idxs[0])
            continue
        non_shortcut = [i for i in idxs if not SHORTCUT_TITLE_RE.search(raw_items[i].get("title", ""))]
        if non_shortcut:
            keep_indices.add(non_shortcut[0])
        else:
            keep_indices.add(idxs[0])

    return [item for idx, item in enumerate(raw_items) if idx in keep_indices]


def extract_tindex_toc_items(content_td, current_tid=None):
    raw_items = []
    tindex_divs = content_td.find_all("div", class_="tindex")
    for tindex_div in tindex_divs:
        for li_tag in tindex_div.find_all("li", onclick=True):
            onclick = li_tag.get("onclick", "")
            if "ajaxget" not in onclick or "viewpid=" not in onclick:
                continue
            if re.search(r"(?:[?&]|&amp;)cp=", onclick):
                continue

            pid_match = re.search(r"viewpid=(\d+)", onclick)
            tid_match = re.search(r"tid=(\d+)", onclick)
            if not pid_match:
                continue

            pid = pid_match.group(1)
            tid = tid_match.group(1) if tid_match else ""
            if current_tid and tid and tid != str(current_tid):
                continue

            title = normalize_chapter_title(li_tag.get_text(" ", strip=True)) or f"章节{len(raw_items) + 1}"
            if tid:
                href = f"https://bbs.yamibo.com/forum.php?mod=redirect&goto=findpost&ptid={tid}&pid={pid}"
            else:
                href = f"https://bbs.yamibo.com/forum.php?mod=viewthread&viewpid={pid}"
            raw_items.append({"pid": pid, "title": title, "href": href})
    return _dedupe_toc_items(raw_items)


def extract_redirect_toc_items(content_td, current_tid=None):
    """提取本帖正文内的 findpost 目录链接（排除引用回复区、点评区与指向其他帖子的传送门）。"""
    raw_items = []
    for a_tag in content_td.find_all("a", href=True):
        if a_tag.find_parent("div", class_="quote") or a_tag.find_parent("div", class_="cm"):
            continue
        href = a_tag.get("href", "")
        if "forum.php?mod=redirect" not in href or "goto=findpost" not in href:
            continue

        pid_match = re.search(r"(?:[?&])pid=(\d+)", href)
        if not pid_match:
            continue

        ptid_match = re.search(r"(?:[?&])ptid=(\d+)", href)
        if current_tid and ptid_match and ptid_match.group(1) != str(current_tid):
            continue

        pid = pid_match.group(1)
        title = normalize_chapter_title(a_tag.get_text(" ", strip=True)) or f"章节{len(raw_items) + 1}"
        raw_items.append({
            "pid": pid,
            "title": title,
            "href": urljoin(FORUM_BASE_URL, href),
        })
    return _dedupe_toc_items(raw_items)


def _measure_nonlink_prose_length(content_td):
    """无副作用地测算楼层去掉引用框、点评区与目录跳转链接后的纯正文字符数。"""
    clone = BeautifulSoup(str(content_td), "html.parser")
    for tag in clone.find_all("div", class_=["quote", "cm", "tindex"]):
        tag.decompose()
    for tag in clone.find_all(["img", "ignore_js_op"]):
        tag.decompose()
    for tag in clone.find_all("i", class_="pstatus"):
        tag.decompose()
    for a_tag in clone.find_all("a", href=re.compile(r"goto=findpost")):
        a_tag.decompose()
    return len(re.sub(r"\s+", "", clone.get_text()))


def _infer_first_post_chapter_title(first_post_tr, toc_items):
    h2 = first_post_tr.find("h2")
    if h2 and h2.get_text(strip=True):
        return normalize_chapter_title(h2.get_text(" ", strip=True))
    first_toc_title = (toc_items[0].get("title") or "") if toc_items else ""
    if re.search(r"(第二[章话节回]|第\s*2\s*[章话节回]|episode\s*2|chapter\s*2|\bep\.?\s*2\b)", first_toc_title, re.IGNORECASE):
        return "第一章"
    return "序章（一楼正文）"


def _maybe_prepend_first_post_prose(author_posts, toc_items, current_tid=None):
    """若 1 楼未收录于目录但包含独立长正文（≥800字），自动补录为首章防止漏掉第一章。"""
    if not author_posts or not toc_items:
        return toc_items
    first_post = author_posts[0]
    first_td = first_post.find("td", class_="t_f")
    if not first_td:
        return toc_items
    first_pid = (first_td.get("id") or "").replace("postmessage_", "").strip()
    if not first_pid or any(item["pid"] == first_pid for item in toc_items):
        return toc_items

    prose_len = _measure_nonlink_prose_length(first_td)
    if prose_len < 800:
        return toc_items

    first_title = _infer_first_post_chapter_title(first_post, toc_items)
    href = (
        f"https://bbs.yamibo.com/forum.php?mod=redirect&goto=findpost&ptid={current_tid}&pid={first_pid}"
        if current_tid
        else f"https://bbs.yamibo.com/forum.php?mod=viewthread&viewpid={first_pid}"
    )
    logger.info(f"检测到 1 楼包含 {prose_len} 字独立正文且未收录于目录，自动补录为「{first_title}」")
    return [{"pid": first_pid, "title": first_title, "href": href, "strip_toc_links": True}] + toc_items


def extract_toc_links_from_first_author_post(soup, author_name, current_tid=None, max_page=1):
    """智能识别作者前 4 篇发言里的有效目录（官方 tindex 优先，手动目录择优并过滤引用/外帖/误判）。"""
    author_posts = []
    for post in soup.find_all("tr"):
        auth_el = post.find("a", class_="xw1")
        if auth_el and auth_el.text.strip() == author_name:
            author_posts.append(post)
            if len(author_posts) >= 4:
                break

    if not author_posts:
        return []

    # 1) 优先识别 Discuz 官方附件式目录（div.tindex）
    for post_index, post in enumerate(author_posts, 1):
        toc_items = extract_tindex_toc_items(post, current_tid=current_tid)
        if len(toc_items) >= (1 if max_page == 1 else 2):
            logger.info(f"在作者第 {post_index} 篇发言中检测到官方目录 {len(toc_items)} 项")
            return _maybe_prepend_first_post_prose(author_posts, toc_items, current_tid=current_tid)

    toc_items = extract_tindex_toc_items(soup, current_tid=current_tid)
    if len(toc_items) >= (1 if max_page == 1 else 2):
        logger.info(f"在页面范围检测到官方目录 {len(toc_items)} 项")
        return _maybe_prepend_first_post_prose(author_posts, toc_items, current_tid=current_tid)

    # 2) 扫描作者前 4 篇发言，择优选取真正的正文目录楼（避免 1 楼插画链接截胡 2/3 楼正文目录）
    best_post_idx = None
    best_items = []
    best_score = -1
    for post_index, post in enumerate(author_posts, 1):
        content_td = post.find("td", class_="t_f")
        if not content_td:
            continue
        items = extract_redirect_toc_items(content_td, current_tid=current_tid)
        if not items:
            continue
        chap_hits = sum(1 for it in items if CHAPTER_TITLE_HINT_RE.search(it.get("title", "")))
        score = len(items) * 10 + chap_hits * 5
        if score > best_score:
            best_score = score
            best_post_idx = post_index
            best_items = items

    if not best_items:
        return []

    min_required = 2 if max_page == 1 else (4 if max_page >= 4 else 3)
    if len(best_items) < min_required:
        logger.info(
            f"作者第 {best_post_idx} 篇发言仅检测到 {len(best_items)} 条本帖链接（当前 {max_page} 页，阈值 {min_required}），"
            "不视为完整目录，自动回退按作者全部楼层抓取"
        )
        return []

    logger.info(f"在作者第 {best_post_idx} 篇发言中智能识别到正文目录 {len(best_items)} 项")
    return _maybe_prepend_first_post_prose(author_posts, best_items, current_tid=current_tid)


def find_first_author_post_content(soup, author_name):
    for post in soup.find_all("tr"):
        auth_el = post.find("a", class_="xw1")
        if auth_el and auth_el.text.strip() == author_name:
            return post.find("td", class_="t_f")
    return None


def extract_cover_image_url_from_first_author_post(soup, author_name):
    content_td = find_first_author_post_content(soup, author_name)
    if not content_td:
        return ""
    img = content_td.find("img", attrs={"inpost": "1"}) or content_td.find("img", id=re.compile(r"^aimg_"))
    if not img:
        return ""
    return _pick_image_url(img)


def extract_post_image_urls(soup, pid):
    content_td = soup.find("td", id=f"postmessage_{pid}")
    if not content_td:
        return []
    urls = []
    seen = set()
    for img in content_td.find_all("img"):
        is_inpost = img.get("inpost") == "1" or bool(re.match(r"^aimg_", img.get("id") or ""))
        if not is_inpost:
            continue
        img_url = _pick_image_url(img)
        if img_url and img_url not in seen:
            seen.add(img_url)
            urls.append(img_url)
    return urls


def post_author_matches_pid(soup, pid, author_name):
    favatar = soup.find(id=f"favatar{pid}")
    if favatar:
        auth_el = favatar.find("a", class_="xw1")
        if auth_el:
            return auth_el.text.strip() == author_name

    postnum = soup.find("a", id=f"postnum{pid}")
    if postnum:
        post_row = postnum.find_parent("tr")
        while post_row:
            prev_author_cell = post_row.find_previous("div", id=f"favatar{pid}")
            if prev_author_cell:
                auth_el = prev_author_cell.find("a", class_="xw1")
                if auth_el:
                    return auth_el.text.strip() == author_name
            post_row = post_row.find_parent("tr")
    return False


def extract_post_content_by_pid(soup, pid, author_name=None, strip_toc_links=False):
    """按 pid 精确提取单个楼层正文（安全清理引用/点评并保留内联排版连贯性）。"""
    if author_name and not post_author_matches_pid(soup, pid, author_name):
        return ""

    content_td = soup.find("td", id=f"postmessage_{pid}")
    if not content_td:
        return ""

    strip_forum_post_noise(content_td, strip_toc_links=strip_toc_links)
    return extract_clean_html_text(content_td, stop_on_cm=True)


def collect_precise_posts_from_page(session, soup, page_url, toc_items, collected, collected_images, save_dir, base_name, export_epub, cancel_event=None):
    found_count = 0
    for idx, item in enumerate(toc_items):
        check_cancelled(cancel_event)
        if idx in collected:
            continue

        pid = item["pid"]
        # 先提取图片 URL（在 extract_post_content_by_pid 清理 img 标签之前）
        img_urls = extract_post_image_urls(soup, pid) if export_epub else []
        chapter_text = extract_post_content_by_pid(
            soup,
            pid,
            None,
            strip_toc_links=bool(item.get("strip_toc_links")),
        )
        if not chapter_text:
            continue

        collected[idx] = chapter_text
        saved_imgs = []
        if export_epub and img_urls:
            image_dir = os.path.join(save_dir, "_epub_images")
            for img_i, img_url in enumerate(img_urls, 1):
                check_cancelled(cancel_event)
                saved = _download_forum_image(
                    session,
                    img_url,
                    page_url,
                    image_dir,
                    f"{base_name}_chap{idx + 1}_img{img_i}",
                    f"章节图片 pid={pid}",
                )
                if saved:
                    saved_imgs.append(saved)
        collected_images[idx] = saved_imgs
        found_count += 1

    return found_count


def build_precise_content_from_toc(
    session,
    first_page_soup,
    first_page_url,
    toc_items,
    author_page_url,
    max_page,
    save_dir,
    base_name,
    export_epub,
    cancel_event=None,
    existing_by_pid=None,
    start_page=1,
    cached_last_page_soup=None,
):
    collected = {}
    collected_images = {}
    reused_chapters = {}
    total = len(toc_items)

    # 增量复用：已存在的目录 pid 直接复用本地旧章节与旧图，跳过网络请求
    if existing_by_pid:
        for idx, item in enumerate(toc_items):
            old_ch = existing_by_pid.get(item["pid"])
            if old_ch is not None:
                reused_chapters[idx] = old_ch
                collected[idx] = "__REUSED__"
                collected_images[idx] = list(old_ch.get("images") or [])

    reused_count = len(reused_chapters)
    need_fetch_init = total - reused_count
    if reused_count:
        logger.info(f"论坛目录增量更新：复用本地 {reused_count}/{total} 章，仅需抓取新增 {need_fetch_init} 章")
        update_status(f"增量更新：已复用 {reused_count}/{total} 章，抓取新增 {need_fetch_init} 章...")
    else:
        update_status(f"当前进度 0/{total}")

    # 1) 先免费利用手头已拉取的页面（第 1 页 soupt 和 末页 cached_last_page_soup），零额外请求！
    if len(collected) < total and first_page_soup is not None:
        found_p1 = collect_precise_posts_from_page(
            session, first_page_soup, first_page_url, toc_items, collected, collected_images, save_dir, base_name, export_epub, cancel_event=cancel_event
        )
        if found_p1:
            logger.info(f"从第 1 页提取到 {found_p1} 个目录楼层，累计 {len(collected)}/{total}")
            update_status(f"当前进度 {len(collected)}/{total}")

    if len(collected) < total and max_page > 1 and cached_last_page_soup is not None:
        last_url = f"{author_page_url}&page={max_page}"
        found_last = collect_precise_posts_from_page(
            session, cached_last_page_soup, last_url, toc_items, collected, collected_images, save_dir, base_name, export_epub, cancel_event=cancel_event
        )
        if found_last:
            logger.info(f"从已缓存末页（第 {max_page}/{max_page} 页）直接提取到 {found_last} 个目录楼层，累计 {len(collected)}/{total}")
            update_status(f"当前进度 {len(collected)}/{total}")

    # 2) 若增量模式下只差 ≤ 5 章，直接走 findpost 点对点补抓，跳过扫描中间作者页！
    remaining_after_cache = total - len(collected)
    should_scan_pages = remaining_after_cache > 0 and not (reused_count > 0 and remaining_after_cache <= 5)

    if should_scan_pages:
        scan_start = max(2, min(max_page, int(start_page or 1))) if reused_count > 0 else 2
        if reused_count > 0 and scan_start > 2:
            logger.info(f"增量扫描跳过前 {scan_start - 1} 页，从第 {scan_start}/{max_page} 页开始扫描")
        for page in range(scan_start, max_page + 1):
            if len(collected) >= total:
                break
            if page == max_page and cached_last_page_soup is not None:
                continue
            check_cancelled(cancel_event)
            page_url = f"{author_page_url}&page={page}"
            logger.info(f"扫描作者页第 {page}/{max_page} 页")
            sleep(random.uniform(0.15, 0.35))
            check_cancelled(cancel_event)
            post_soup, final_url = _fetch_forum_soup(
                session, page_url, referer=author_page_url, cancel_event=cancel_event, label=f"作者页第 {page}/{max_page} 页"
            )
            found_count = collect_precise_posts_from_page(
                session, post_soup, final_url, toc_items, collected, collected_images, save_dir, base_name, export_epub, cancel_event=cancel_event
            )
            if found_count:
                logger.info(f"当前页面提取到 {found_count} 个目录楼层，累计 {len(collected)}/{total}")
                update_status(f"当前进度 {len(collected)}/{total}")

            if len(collected) >= total:
                logger.info("所有目录楼层已收集完毕，提前结束作者页扫描")
                break

    if len(collected) < total:
        logger.info(f"仍有 {total - len(collected)} 个目录项未收集，按目录链接点对点补抓")
        for idx, item in enumerate(toc_items, 1):
            check_cancelled(cancel_event)
            item_index = idx - 1
            if item_index in collected:
                continue

            logger.info(f"补抓目录链接第 {idx}/{total} 项：{item['title']} (pid={item['pid']})")
            update_status(f"补抓第 {len(collected)}/{total} 章...")
            sleep(random.uniform(0.15, 0.35))
            check_cancelled(cancel_event)
            post_soup, final_url = _fetch_forum_soup(
                session, item["href"], referer=author_page_url, cancel_event=cancel_event, label=f"补抓章节 {item['title']}"
            )
            found_count = collect_precise_posts_from_page(
                session, post_soup, final_url, toc_items, collected, collected_images, save_dir, base_name, export_epub, cancel_event=cancel_event
            )
            if found_count:
                update_status(f"当前进度 {len(collected)}/{total}")
            if len(collected) >= total:
                break

    chapters = []
    for idx, item in enumerate(toc_items):
        if idx in reused_chapters:
            old_ch = reused_chapters[idx]
            chapters.append({
                "pid": item["pid"],
                "title": old_ch.get("title") or item["title"] or f"第 {len(chapters) + 1} 章",
                "body": old_ch.get("body") or "",
                "images": list(old_ch.get("images") or []),
            })
            continue
        chapter_text = collected.get(idx, "")
        if not chapter_text:
            logger.warning(f"目录项未抓到正文，已跳过：{item['title']} (pid={item['pid']})")
            continue
        raw_title = item["title"] or f"第 {len(chapters) + 1} 章"
        final_title, final_body = dedupe_chapter_title_and_body(raw_title, chapter_text)
        chapters.append({
            "pid": item["pid"],
            "title": final_title or raw_title,
            "body": final_body,
            "images": collected_images.get(idx, []),
        })

    return chapters, reused_count


def get_max_page(soup):
    """获取总页数（适配百合会分页结构，优先 title 属性，分页链接兜底）。"""
    page_span = soup.find("span", title=lambda t: t and t.startswith("共") and t.endswith("页"))
    if page_span:
        title_match = re.search(r"共\s*(\d+)\s*页", page_span.get("title", ""))
        if title_match:
            return int(title_match.group(1))
        text_match = re.search(r"(\d+)\s*页", page_span.text)
        if text_match:
            return int(text_match.group(1))

    page_links = soup.find_all("a", href=re.compile(r"page=\d+"))
    max_page = 1
    for link in page_links:
        link_match = re.search(r"page=(\d+)", link.get("href", ""))
        if link_match:
            current_page = int(link_match.group(1))
            if current_page > max_page:
                max_page = current_page
    return max_page


def get_authorid_from_page(soup):
    author_link = soup.find("a", href=re.compile(r"authorid=\d+"), string="只看该作者")
    if not author_link:
        raise Exception("未找到'只看该作者'的链接，无法获取authorid")
    href = author_link["href"]
    authorid_match = re.search(r"authorid=(\d+)", href)
    if not authorid_match:
        raise Exception("无法从'只看该作者'链接中提取authorid")
    return authorid_match.group(1)


def get_tid_from_url(url_or_tid):
    """从 URL 中提取 tid，或直接返回纯数字 tid。"""
    if isinstance(url_or_tid, int) or (isinstance(url_or_tid, str) and url_or_tid.isdigit()):
        return str(url_or_tid)
    if not isinstance(url_or_tid, str):
        raise Exception("输入类型错误，仅支持字符串（URL/纯数字）或整数类型的tid")

    tid_match = re.search(r"(?:^|[?&#])p?tid=(\d+)\b", url_or_tid, flags=re.IGNORECASE)
    if tid_match:
        return tid_match.group(1)

    thread_match = re.search(r"thread-(\d+)(?:-\d+-\d+\.html|\b)", url_or_tid, flags=re.IGNORECASE)
    if thread_match:
        return thread_match.group(1)

    raise Exception(f"无法从输入[{url_or_tid}]中提取tid，不支持的格式")


def find_core_title_and_modifiers(title):
    bracket_pairs = {
        "[": "]", "【": "】", "（": "）", "(": ")", "「": "」", "［": "］"
    }
    left_brackets = set(bracket_pairs.keys())
    right_brackets = set(bracket_pairs.values())

    start_idx = 0
    i = 0
    while i < len(title):
        char = title[i]
        if char in left_brackets:
            right_bracket = bracket_pairs[char]
            count = 1
            end_pos = -1
            for j in range(i + 1, len(title)):
                j_char = title[j]
                if j_char == char:
                    count += 1
                elif j_char == right_bracket:
                    count -= 1
                    if count == 0:
                        end_pos = j
                        break
            if end_pos != -1:
                i = end_pos + 1
                start_idx = i
                continue
        if char.strip() != "":
            break
        i += 1

    end_idx = len(title) - 1
    i = len(title) - 1
    while i >= start_idx:
        char = title[i]
        if char in right_brackets:
            left_bracket = None
            for l_ch, r_ch in bracket_pairs.items():
                if r_ch == char:
                    left_bracket = l_ch
                    break
            if not left_bracket:
                i -= 1
                continue
            count = 1
            start_pos = -1
            for j in range(i - 1, -1, -1):
                j_char = title[j]
                if j_char == char:
                    count += 1
                elif j_char == left_bracket:
                    count -= 1
                    if count == 0:
                        start_pos = j
                        break
            if start_pos != -1:
                i = start_pos - 1
                end_idx = i
                continue
        if char.strip() != "":
            break
        i -= 1

    core_title = title[start_idx:end_idx + 1].strip()
    modifier_blocks = []
    full_non_core = title[:start_idx] + title[end_idx + 1:]

    temp_str = full_non_core
    i = 0
    while i < len(temp_str):
        char = temp_str[i]
        if char in left_brackets:
            right_bracket = bracket_pairs[char]
            count = 1
            end_pos = -1
            for j in range(i + 1, len(temp_str)):
                j_char = temp_str[j]
                if j_char == char:
                    count += 1
                elif j_char == right_bracket:
                    count -= 1
                    if count == 0:
                        end_pos = j
                        break
            if end_pos != -1:
                modifier_blocks.append(temp_str[i:end_pos + 1])
                temp_str = temp_str[:i] + temp_str[end_pos + 1:]
                i = 0
                continue
        i += 1

    return core_title + "".join(modifier_blocks)


def _extract_last_page_post_fingerprint(page_soup):
    """提取作者最后一页的楼层 pid、编辑时间与末尾正文长度，用于精准判断帖子是否有更新。"""
    if page_soup is None:
        return {}
    pids = []
    last_len = 0
    last_edit = ""
    for td in page_soup.find_all("td", id=re.compile(r"^postmessage_\d+$")):
        pid = td.get("id", "").replace("postmessage_", "")
        pids.append(pid)
        last_len = len(td.get_text("", strip=True))
        pstatus = td.find("i", class_="pstatus")
        if pstatus:
            last_edit = pstatus.get_text(" ", strip=True)
    return {
        "pids": pids,
        "last_len": last_len,
        "last_edit": last_edit,
    }


def _compute_forum_remote_signature(title, max_page, toc_items, last_page_soup):
    payload = {
        "title": title or "",
        "max_page": int(max_page or 1),
        "toc_pids": [str(item.get("pid", "")) for item in (toc_items or [])],
        "last_page": _extract_last_page_post_fingerprint(last_page_soup),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def handle_forum_url(
    url,
    save_dir,
    export_txt,
    export_epub,
    skip_toc_detection=False,
    cancel_event=None,
    expected_signature="",
    prev_sync_state=None,
    prev_files=None,
):
    """纯 HTTP + 持久化 Cookie 抓取百合会论坛文章（零浏览器弹窗、零 WebDriver、不保存明文密码）。

    若未登录或登录态失效，则抛出 ForumLoginRequiredError 交由主界面自动拉起内置网页登录。
    """
    try:
        logger.info("===== 开始论坛抓取（纯 HTTP 模式） =====")
        start_time = time.time()
        check_cancelled(cancel_event)
        session = create_forum_session()

        update_status("正在校验论坛登录态...")
        logged_in, logged_user = check_forum_session(session)
        check_cancelled(cancel_event)
        if logged_in:
            notify_login_state(True, logged_user)
            logger.info(f"复用已保存论坛登录态：{logged_user}")
        else:
            notify_login_state(False, "")
            raise ForumLoginRequiredError("尚未登录百合会论坛，将自动打开内置网页登录。")

        check_cancelled(cancel_event)
        update_status("正在加载帖子首页...")
        soup, _ = _fetch_forum_soup(session, url, cancel_event=cancel_event, label="帖子首页")

        authorid_match = re.search(r"authorid=(\d+)", url)
        authorid = authorid_match.group(1) if authorid_match else get_authorid_from_page(soup)
        tid = get_tid_from_url(url)
        title = soup.find("span", id="thread_subject").text.strip() if soup.find("span", id="thread_subject") else "未命名小说"
        title = find_core_title_and_modifiers(title)
        author = soup.find("a", class_="xw1").text.strip() if soup.find("a", class_="xw1") else "未知作者"
        logger.info(f"解析帖子成功：《{title}》 作者：{author} (tid={tid})")

        base_forum_url = "https://bbs.yamibo.com/forum.php"
        author_page_base = f"{base_forum_url}?mod=viewthread&tid={tid}&extra=&authorid={authorid}"
        page_url = f"{author_page_base}&page=1"

        check_cancelled(cancel_event)
        update_status("正在分析作者楼层与目录...")
        soupt, first_final_url = _fetch_forum_soup(session, page_url, referer=url, cancel_event=cancel_event, label="作者页第 1 页")
        max_page = get_max_page(soupt)
        logger.info(f"作者页总页数：{max_page}")

        chapters = []
        cover_image_path = None
        base_name = f"{clean_filename(title)}_{clean_filename(author)}"

        if skip_toc_detection:
            logger.info("当前为「全楼层」模式，直接按作者全部楼层抓取")
            toc_items = []
        else:
            toc_items = extract_toc_links_from_first_author_post(soupt, author, current_tid=tid, max_page=max_page)

        # 若携带上次指纹（书库「更新」检查），先轻量化对比最后一页与目录，无变化直接跳过全量抓取
        cached_last_page_soup = soupt if max_page == 1 else None
        remote_signature = ""
        if expected_signature:
            check_cancelled(cancel_event)
            update_status("正在检查帖子是否有新内容...")
            if max_page > 1:
                cached_last_page_soup, _ = _fetch_forum_soup(
                    session,
                    f"{author_page_base}&page={max_page}",
                    referer=author_page_base,
                    cancel_event=cancel_event,
                    label=f"作者末页（第 {max_page}/{max_page} 页）",
                )
            remote_signature = _compute_forum_remote_signature(title, max_page, toc_items, cached_last_page_soup)
            if remote_signature == expected_signature:
                elapsed = time.time() - start_time
                logger.info(f"检查更新完成（耗时 {elapsed:.1f}s）：《{title}》无新内容，跳过下载")
                update_status(f"《{title}》已是最新，无需更新")
                return {
                    "up_to_date": True,
                    "title": title,
                    "author": author,
                    "remote_signature": remote_signature,
                }
            logger.info(f"检测到《{title}》有新内容，开始增量/全量重新抓取...")

        # 尝试从本地已有文件加载旧章节与旧封面，用于真·增量追更
        reused_cover_path = None
        existing_toc_by_pid = None
        existing_full_chapters = None
        existing_full_pids = None
        prev_last_page = 1
        reuse_dir = os.path.join(save_dir, "_epub_reuse")
        if isinstance(prev_sync_state, dict) and prev_files:
            prev_mode = prev_sync_state.get("mode")
            prev_keys = prev_sync_state.get("chapter_keys") or []
            prev_last_page = max(1, int(prev_sync_state.get("last_max_page") or 1))
            if toc_items and prev_mode == "forum_toc" and prev_keys:
                old_chaps, old_cov = load_local_book_chapters(
                    prev_files, len(prev_keys), reuse_dir, need_epub_assets=export_epub
                )
                if old_chaps and len(old_chaps) == len(prev_keys):
                    cand_map = {str(k): ch for k, ch in zip(prev_keys, old_chaps)}
                    if any(item["pid"] in cand_map for item in toc_items):
                        existing_toc_by_pid = cand_map
                        reused_cover_path = old_cov
            elif not toc_items and prev_mode == "forum_full" and prev_keys:
                old_chaps, old_cov = load_local_book_chapters(
                    prev_files, len(prev_keys), reuse_dir, need_epub_assets=export_epub
                )
                if old_chaps and len(old_chaps) == len(prev_keys):
                    existing_full_chapters = old_chaps
                    existing_full_pids = [str(k) for k in prev_keys]
                    reused_cover_path = old_cov

        if export_epub:
            if reused_cover_path and os.path.isfile(reused_cover_path):
                cover_image_path = reused_cover_path
                logger.info("增量更新：已直接复用本地旧 EPUB 封面")
            else:
                check_cancelled(cancel_event)
                cover_url = extract_cover_image_url_from_first_author_post(soupt, author)
                if cover_url:
                    cover_image_path = _download_forum_image(
                        session,
                        cover_url,
                        first_final_url,
                        os.path.join(save_dir, "_epub_covers"),
                        f"{base_name}_cover",
                        "EPUB封面",
                    )

        reused_count = 0
        sync_state = None
        if toc_items:
            logger.info(f"智能识别到正文目录 {len(toc_items)} 项，启用 pid 精确下载模式")
            if not existing_toc_by_pid:
                update_status(f"检测到目录，开始高速抓取 {len(toc_items)} 章...")
            chapters, reused_count = build_precise_content_from_toc(
                session,
                soupt,
                first_final_url,
                toc_items,
                author_page_base,
                max_page,
                save_dir,
                base_name,
                export_epub,
                cancel_event=cancel_event,
                existing_by_pid=existing_toc_by_pid,
                start_page=prev_last_page,
                cached_last_page_soup=cached_last_page_soup,
            )
            if not chapters:
                raise Exception("检测到目录，但没有成功提取到任何章节正文")
            sync_state = {
                "mode": "forum_toc",
                "chapter_keys": [str(c.get("pid") or "") for c in chapters],
                "last_max_page": int(max_page),
            }
            if not remote_signature:
                if max_page > 1 and cached_last_page_soup is None:
                    try:
                        cached_last_page_soup, _ = _fetch_forum_soup(
                            session,
                            f"{author_page_base}&page={max_page}",
                            referer=author_page_base,
                            cancel_event=cancel_event,
                            label=f"作者末页（第 {max_page}/{max_page} 页）",
                        )
                    except Exception:
                        cached_last_page_soup = None
                remote_signature = _compute_forum_remote_signature(title, max_page, toc_items, cached_last_page_soup)
        elif existing_full_chapters and existing_full_pids:
            # 全楼层模式增量更新：直接从上次末页往后扫，跳过前面全部旧页！
            scan_start = max(1, min(max_page, prev_last_page))
            logger.info(
                f"启用全楼层增量更新：跳过前 {scan_start - 1} 页，复用本地 {len(existing_full_chapters)} 节，从第 {scan_start}/{max_page} 页开始扫描"
            )
            chapters = [
                {
                    "pid": pid,
                    "title": ch.get("title") or "",
                    "body": ch.get("body") or "",
                    "images": list(ch.get("images") or []),
                }
                for pid, ch in zip(existing_full_pids, existing_full_chapters)
            ]
            reused_count = len(chapters)
            old_pid_set = set(existing_full_pids)
            last_old_pid = existing_full_pids[-1]

            for page_idx in range(scan_start, max_page + 1):
                check_cancelled(cancel_event)
                update_status(f"增量扫描第 {page_idx}/{max_page} 页...")
                if page_idx == 1:
                    page_soup = soupt
                elif page_idx == max_page and cached_last_page_soup is not None:
                    page_soup = cached_last_page_soup
                else:
                    sleep(random.uniform(0.15, 0.35))
                    check_cancelled(cancel_event)
                    page_soup, _ = _fetch_forum_soup(
                        session, f"{author_page_base}&page={page_idx}", referer=author_page_base, cancel_event=cancel_event, label=f"作者页第 {page_idx}/{max_page} 页"
                    )
                    if page_idx == max_page:
                        cached_last_page_soup = page_soup

                for post_ch in extract_novel_posts(page_soup, author, False):
                    p_pid = str(post_ch.get("pid") or "")
                    if p_pid and p_pid == last_old_pid:
                        # 作者若原地编辑续写了末层，同步更新这一层
                        chapters[-1] = post_ch
                    elif not p_pid or p_pid not in old_pid_set:
                        chapters.append(post_ch)
                        if p_pid:
                            old_pid_set.add(p_pid)

            sync_state = {
                "mode": "forum_full",
                "chapter_keys": [str(c.get("pid") or "") for c in chapters],
                "last_max_page": int(max_page),
            }
            if not remote_signature:
                remote_signature = _compute_forum_remote_signature(title, max_page, toc_items, cached_last_page_soup)
        else:
            logger.info(f"按作者全部楼层抓取，共 {max_page} 页")
            update_status(f"正在抓取第 1/{max_page} 页...")
            chapters = extract_novel_posts(soupt, author, False)
            for page_idx in range(2, max_page + 1):
                check_cancelled(cancel_event)
                update_status(f"正在抓取第 {page_idx}/{max_page} 页...")
                if page_idx == max_page and cached_last_page_soup is not None:
                    next_soup = cached_last_page_soup
                else:
                    sleep(random.uniform(0.15, 0.35))
                    check_cancelled(cancel_event)
                    next_soup, _ = _fetch_forum_soup(
                        session, f"{author_page_base}&page={page_idx}", referer=author_page_base, cancel_event=cancel_event, label=f"作者页第 {page_idx}/{max_page} 页"
                    )
                    if page_idx == max_page:
                        cached_last_page_soup = next_soup
                chapters.extend(extract_novel_posts(next_soup, author, False))
            if not chapters:
                raise Exception("未提取到任何作者正文楼层")
            sync_state = {
                "mode": "forum_full",
                "chapter_keys": [str(c.get("pid") or "") for c in chapters],
                "last_max_page": int(max_page),
            }
            if not remote_signature:
                remote_signature = _compute_forum_remote_signature(title, max_page, toc_items, cached_last_page_soup)

        check_cancelled(cancel_event)
        os.makedirs(save_dir, exist_ok=True)
        saved_files = []
        if export_txt:
            file_path = os.path.join(save_dir, f"{base_name}.txt")
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(format_novel_txt(title, author, chapters))
            saved_files.append(file_path)
        if export_epub:
            epub_path = os.path.join(save_dir, f"{base_name}.epub")
            build_epub(
                title,
                author,
                output_path=epub_path,
                chapters=chapters,
                cover_image_path=cover_image_path,
            )
            saved_files.append(epub_path)
        cleanup_epub_temp_dirs(save_dir)

        elapsed = time.time() - start_time
        added_count = max(0, len(chapters) - reused_count)
        if reused_count > 0:
            logger.info(f"增量更新成功（耗时 {elapsed:.1f}s，复用 {reused_count} 章、新增 {added_count} 章）：{', '.join(saved_files)}")
            update_status(f"增量更新完成（复用 {reused_count} / 新增 {added_count}，耗时 {elapsed:.1f}s）")
        else:
            logger.info(f"保存成功（耗时 {elapsed:.1f}s）：{', '.join(saved_files)}")
            update_status(f"下载完成（用时 {elapsed:.1f}s），已保存！")
        return {
            "up_to_date": False,
            "title": title,
            "author": author,
            "saved_files": saved_files,
            "chapter_count": len(chapters) if toc_items else None,
            "remote_signature": remote_signature,
            "sync_state": sync_state,
            "reused_count": reused_count,
        }

    except (ForumLoginRequiredError, DownloadCancelledError):
        if save_dir:
            cleanup_epub_temp_dirs(save_dir)
        raise

    except Exception as e:
        err = f"失败：{e}\n{traceback.format_exc()}"
        logger.error(err)
        err_title, status_short, err_dialog = format_user_error(
            e,
            log_path=get_data_file_path("crawl_log.log"),
            stage="download",
        )
        update_status(status_short, "red")
        show_error(err_title, err_dialog)

    finally:
        logger.info("===== 论坛抓取结束 =====\n")
