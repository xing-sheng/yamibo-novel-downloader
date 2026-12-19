import base64
import logging
import os
import platform
import re
import shutil
import sys
import tempfile
import time
import traceback
from time import sleep
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

from .driver_update import ensure_driver_ready
from .epub_builder import build_epub
from .error_messages import format_user_error
from .login import forum_login_required, get_page_text, login_bbs_with_popup
from .ui_bridge import show_error, update_status
from .utils import clean_filename, cleanup_epub_temp_dirs, find_browser_executable

logger = logging.getLogger(__name__)

def extract_novel_content(soup, author_name, skip_flag):
    """
    提取小说内容，过滤quote块
    支持跳过所有可跳转标题（href含forum.php?mod=redirect的a标签），保留其他所有文本
    :param soup: BeautifulSoup对象
    :param author_name: 目标作者名
    :param skip_flag: 是否跳过可跳转标题
    :return: 提取的小说内容
    """
    content = ""
    for post in soup.find_all('tr'):
        # 匹配目标作者的帖子
        auth_el = post.find('a', class_='xw1')
        if not auth_el or auth_el.text.strip() != author_name:
            continue
        
        tindex_content = ""
        if not skip_flag:
            # 提取外层独立目录（之前的逻辑保留）
            pcb_div = post.find('div', class_='pcb')
            
            if pcb_div:
                tindex_div = pcb_div.find('div', class_='tindex')
                if tindex_div:
                    tindex_content = "【目录】\n"
                    for li in tindex_div.find_all('li'):
                        margin_left = li.get('style', '')
                        if 'margin-left:2em' in margin_left:
                            tindex_content += f"  {li.text.strip()}\n"
                        else:
                            tindex_content += f"{li.text.strip()}\n"
                    tindex_content += "\n\n"
        
        # 找正文所在的td.t_f
        content_td = post.find('td', class_='t_f')
        if not content_td:
            continue

        h2_title = post.find('h2')
        post_title = ""
        if h2_title and h2_title.text.strip():
            post_title = h2_title.text.strip() + "\n\n"
        
        # 删除quote块
        quote = content_td.find('div', class_='quote')
        if quote:
            quote.parent.decompose()
        
        # 移除无关元素
        for elem in ['img', 'ignore_js_op', ('i', {'class': 'pstatus'})]:
            tag_name, attrs = elem if isinstance(elem, tuple) else (elem, {})
            for tag in content_td.find_all(tag_name, attrs=attrs):
                tag.decompose()
        
        # ========== 核心修复：批量移除所有符合特征的a标签（不管嵌套） ==========
        if skip_flag:
            # 找到所有href含redirect的a标签，直接删除（包括标签和里面的文本）
            for a_tag in content_td.find_all('a', href=re.compile(r'forum\.php\?mod=redirect')):
                a_tag.decompose()  # 彻底移除这个a标签
        
        # ========== 提取清理后的文本 ==========
        in_reply = False
        post_content = ""
        
        for el in content_td.children:
            if in_reply:
                break
            
            # 过滤回复相关div
            if el.name == 'div' and el.get('class') and 'cm' in el.get('class'):
                in_reply = True
                break
            
            # 提取文本并清理
            if el.name or isinstance(el, str):
                text = el.get_text(separator='\n').strip() if el.name else el.strip()
                if clean_text := re.sub(r'\n+', '\n', text):
                    post_content += clean_text + "\n"
        
        # 合并独立目录和正文
        full_post_content = tindex_content + post_content
        
        if full_post_content.strip():
            content += post_title + full_post_content + "\n\n\n\n\n============================\n\n\n\n\n"
    
    return content.rstrip() + "\n\n\n\n\n\n\n"


def normalize_chapter_title(text):
    return re.sub(r'\s+', ' ', text or '').strip()


def extract_tindex_toc_items(content_td):
    toc_items = []
    seen_pids = set()
    tindex_divs = content_td.find_all('div', class_='tindex')
    for tindex_div in tindex_divs:
        for li_tag in tindex_div.find_all('li', onclick=True):
            onclick = li_tag.get('onclick', '')
            if 'ajaxget' not in onclick or 'viewpid=' not in onclick:
                continue
            if re.search(r'(?:[?&]|&amp;)cp=', onclick):
                continue

            pid_match = re.search(r'viewpid=(\d+)', onclick)
            tid_match = re.search(r'tid=(\d+)', onclick)
            if not pid_match:
                continue

            pid = pid_match.group(1)
            if pid in seen_pids:
                continue

            title = normalize_chapter_title(li_tag.get_text(" ", strip=True)) or f"章节{len(toc_items) + 1}"
            tid = tid_match.group(1) if tid_match else ""
            if tid:
                href = f"https://bbs.yamibo.com/forum.php?mod=redirect&goto=findpost&ptid={tid}&pid={pid}"
            else:
                href = f"https://bbs.yamibo.com/forum.php?mod=viewthread&viewpid={pid}"
            toc_items.append({
                "pid": pid,
                "title": title,
                "href": href,
            })
            seen_pids.add(pid)

    return toc_items


def extract_redirect_toc_items(content_td):
    toc_items = []
    seen_pids = set()
    for a_tag in content_td.find_all('a', href=True):
        href = a_tag.get('href', '')
        if 'forum.php?mod=redirect' not in href or 'goto=findpost' not in href:
            continue

        pid_match = re.search(r'(?:[?&])pid=(\d+)', href)
        if not pid_match:
            continue

        pid = pid_match.group(1)
        if pid in seen_pids:
            continue

        title = normalize_chapter_title(a_tag.get_text(" ", strip=True)) or f"章节{len(toc_items) + 1}"
        toc_items.append({
            "pid": pid,
            "title": title,
            "href": urljoin("https://bbs.yamibo.com/", href),
        })
        seen_pids.add(pid)

    return toc_items


def extract_toc_links_from_first_author_post(soup, author_name):
    """从作者第一页的前三篇发言里提取 Discuz findpost 目录链接。"""
    author_posts = []
    for post in soup.find_all('tr'):
        auth_el = post.find('a', class_='xw1')
        if auth_el and auth_el.text.strip() == author_name:
            author_posts.append(post)
            if len(author_posts) >= 3:
                break

    if not author_posts:
        return []

    for post_index, post in enumerate(author_posts, 1):
        content_td = post.find('td', class_='t_f')
        if not content_td:
            continue

        toc_items = extract_tindex_toc_items(post)
        if toc_items:
            logger.info(f"在作者第 {post_index} 篇发言中检测到附件式目录链接 {len(toc_items)} 个")
            return toc_items

    toc_items = extract_tindex_toc_items(soup)
    if toc_items:
        logger.info(f"Detected tindex toc from page scope: {len(toc_items)} items")
        return toc_items

    for post_index, post in enumerate(author_posts, 1):
        content_td = post.find('td', class_='t_f')
        if not content_td:
            continue

        toc_items = extract_redirect_toc_items(content_td)
        if toc_items:
            logger.info(f"在作者第 {post_index} 篇发言中检测到普通跳转目录链接 {len(toc_items)} 个")
            return toc_items

    return []


def find_first_author_post_content(soup, author_name):
    for post in soup.find_all('tr'):
        auth_el = post.find('a', class_='xw1')
        if auth_el and auth_el.text.strip() == author_name:
            return post.find('td', class_='t_f')
    return None


def extract_cover_image_info_from_first_author_post(soup, author_name):
    content_td = find_first_author_post_content(soup, author_name)
    if not content_td:
        return None

    img = content_td.find('img', attrs={'inpost': '1'}) or content_td.find('img', id=re.compile(r'^aimg_'))
    if not img:
        return None

    return {
        "id": img.get("id"),
        "aid": img.get("aid"),
    }


def save_image_from_canvas(driver, element, image_path, log_label):
    script = """
        const img = arguments[0];
        const done = arguments[arguments.length - 1];
        function exportImage() {
            try {
                const width = img.naturalWidth || img.width;
                const height = img.naturalHeight || img.height;
                if (!width || !height) {
                    done({ok: false, error: 'image has no natural size'});
                    return;
                }
                const canvas = document.createElement('canvas');
                canvas.width = width;
                canvas.height = height;
                const ctx = canvas.getContext('2d');
                ctx.drawImage(img, 0, 0, width, height);
                done({ok: true, dataUrl: canvas.toDataURL('image/png'), width, height});
            } catch (err) {
                done({ok: false, error: String(err)});
            }
        }
        if (img.complete && (img.naturalWidth || img.width)) {
            exportImage();
        } else {
            img.onload = exportImage;
            img.onerror = () => done({ok: false, error: 'image load failed'});
            setTimeout(() => done({ok: false, error: 'image load timeout'}), 5000);
        }
    """
    result = driver.execute_async_script(script, element)
    if not result or not result.get("ok"):
        logger.warning(f"canvas方式保存{log_label}失败：{result}")
        return None

    data_url = result.get("dataUrl", "")
    if "," not in data_url:
        logger.warning(f"canvas方式保存{log_label}失败：未返回dataUrl")
        return None

    os.makedirs(os.path.dirname(image_path), exist_ok=True)
    with open(image_path, "wb") as f:
        f.write(base64.b64decode(data_url.split(",", 1)[1]))
    logger.info(f"已通过canvas保存{log_label}：{image_path} ({result.get('width')}x{result.get('height')})")
    return image_path


def save_cover_from_image_canvas(driver, element, save_dir, base_name):
    cover_dir = os.path.join(save_dir, "_epub_covers")
    cover_path = os.path.join(cover_dir, f"{base_name}_cover.png")
    return save_image_from_canvas(driver, element, cover_path, "完整EPUB封面")


def save_cover_from_visible_element(driver, image_info, save_dir, base_name):
    if not image_info:
        return None

    selectors = []
    if image_info.get("id"):
        selectors.append((By.ID, image_info["id"]))
    if image_info.get("aid"):
        selectors.append((By.CSS_SELECTOR, f'img[aid="{image_info["aid"]}"]'))
    selectors.extend([
        (By.CSS_SELECTOR, 'td.t_f img[inpost="1"]'),
        (By.CSS_SELECTOR, 'td.t_f img[id^="aimg_"]'),
    ])

    for by, selector in selectors:
        try:
            element = WebDriverWait(driver, 5).until(EC.presence_of_element_located((by, selector)))
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", element)
            sleep(0.5)
            canvas_path = save_cover_from_image_canvas(driver, element, save_dir, base_name)
            if canvas_path:
                return canvas_path

            cover_dir = os.path.join(save_dir, "_epub_covers")
            os.makedirs(cover_dir, exist_ok=True)
            cover_path = os.path.join(cover_dir, f"{base_name}_cover.png")
            element.screenshot(cover_path)
            if os.path.exists(cover_path) and os.path.getsize(cover_path) > 0:
                logger.info(f"已通过页面截图保存EPUB封面：{cover_path}")
                return cover_path
        except Exception as e:
            logger.warning(f"页面截图方式保存封面失败（{selector}）：{e}")

    return None


def post_author_matches_pid(soup, pid, author_name):
    favatar = soup.find(id=f'favatar{pid}')
    if favatar:
        auth_el = favatar.find('a', class_='xw1')
        if auth_el:
            return auth_el.text.strip() == author_name

    postnum = soup.find('a', id=f'postnum{pid}')
    if postnum:
        post_row = postnum.find_parent('tr')
        while post_row:
            prev_author_cell = post_row.find_previous('div', id=f'favatar{pid}')
            if prev_author_cell:
                auth_el = prev_author_cell.find('a', class_='xw1')
                if auth_el:
                    return auth_el.text.strip() == author_name
            post_row = post_row.find_parent('tr')

    return False


def extract_post_content_by_pid(soup, pid, author_name=None):
    """按 pid 精确提取单个楼层正文。"""
    if author_name and not post_author_matches_pid(soup, pid, author_name):
        return ""

    content_td = soup.find('td', id=f'postmessage_{pid}')
    if not content_td:
        return ""

    quote = content_td.find('div', class_='quote')
    if quote:
        quote.parent.decompose()

    for elem in ['img', 'ignore_js_op', ('i', {'class': 'pstatus'})]:
        tag_name, attrs = elem if isinstance(elem, tuple) else (elem, {})
        for tag in content_td.find_all(tag_name, attrs=attrs):
            tag.decompose()

    post_content = ""
    for el in content_td.children:
        if el.name == 'div' and el.get('class') and 'cm' in el.get('class'):
            break

        if el.name or isinstance(el, str):
            text = el.get_text(separator='\n').strip() if el.name else el.strip()
            if clean_text := re.sub(r'\n+', '\n', text):
                post_content += clean_text + "\n"

    return post_content.strip()


def save_post_images_from_page(driver, pid, save_dir, base_name, toc_index):
    image_paths = []
    selectors = [
        f'#postmessage_{pid} img[inpost="1"]',
        f'#postmessage_{pid} img[id^="aimg_"]',
    ]
    seen = set()

    for selector in selectors:
        try:
            elements = driver.find_elements(By.CSS_SELECTOR, selector)
        except Exception as e:
            logger.warning(f"查找章节图片失败：pid={pid} selector={selector} err={e}")
            continue

        for element in elements:
            try:
                element_id = element.get_attribute("id") or element.get_attribute("aid") or str(len(seen))
                if element_id in seen:
                    continue
                seen.add(element_id)

                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", element)
                sleep(0.2)
                image_dir = os.path.join(save_dir, "_epub_images")
                image_path = os.path.join(image_dir, f"{base_name}_chap{toc_index + 1}_img{len(image_paths) + 1}.png")
                saved_path = save_image_from_canvas(driver, element, image_path, f"章节图片 pid={pid}")

                if not saved_path:
                    os.makedirs(image_dir, exist_ok=True)
                    element.screenshot(image_path)
                    if os.path.exists(image_path) and os.path.getsize(image_path) > 0:
                        saved_path = image_path
                        logger.info(f"已通过页面截图保存章节图片：{image_path}")

                if saved_path:
                    image_paths.append(saved_path)
            except Exception as e:
                logger.warning(f"保存章节图片失败：pid={pid} err={e}")

    return image_paths


def collect_precise_posts_from_page(driver, soup, toc_items, collected, collected_images, save_dir, base_name):
    found_count = 0
    for idx, item in enumerate(toc_items):
        if idx in collected:
            continue

        chapter_text = extract_post_content_by_pid(soup, item["pid"], None)
        if not chapter_text:
            continue

        collected[idx] = chapter_text
        collected_images[idx] = save_post_images_from_page(driver, item["pid"], save_dir, base_name, idx)
        found_count += 1

    return found_count


def build_precise_content_from_toc(driver, toc_items, tid, author_name, author_page_url, max_page, save_dir, base_name):
    collected = {}
    collected_images = {}
    total = len(toc_items)
    update_status(f"当前进度 {len(collected)}/{total}")

    for page in range(1, max_page + 1):
        page_url = author_page_url if page == 1 else f"{author_page_url}&page={page}"
        logger.info(f"扫描作者页第 {page}/{max_page} 页")
        update_status(f"当前进度 {len(collected)}/{total}")

        driver.get(page_url)
        WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.TAG_NAME, 'body')))
        post_soup = BeautifulSoup(driver.page_source, 'html.parser')
        found_count = collect_precise_posts_from_page(driver, post_soup, toc_items, collected, collected_images, save_dir, base_name)
        if found_count:
            logger.info(f"当前页面一次提取到 {found_count} 个目录楼层，累计 {len(collected)}/{total}")
            update_status(f"当前进度 {len(collected)}/{total}")

        if len(collected) >= total:
            logger.info("所有目录楼层已收集完毕，提前结束作者页扫描")
            break

    if len(collected) < total:
        logger.info(f"作者页扫描后仍缺少 {total - len(collected)} 个目录项，按目录链接补抓")
        for idx, item in enumerate(toc_items, 1):
            item_index = idx - 1
            if item_index in collected:
                continue

            logger.info(f"补抓目录链接第 {idx}/{total} 项：{item['title']} (pid={item['pid']})")
            update_status(f"当前进度 {len(collected)}/{total}")
            driver.get(item["href"])
            WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.TAG_NAME, 'body')))
            post_soup = BeautifulSoup(driver.page_source, 'html.parser')
            found_count = collect_precise_posts_from_page(driver, post_soup, toc_items, collected, collected_images, save_dir, base_name)
            if found_count:
                logger.info(f"目录链接页面一次提取到 {found_count} 个目录楼层，累计 {len(collected)}/{total}")
                update_status(f"当前进度 {len(collected)}/{total}")

            if len(collected) >= total:
                logger.info("所有目录楼层已收集完毕，提前结束目录链接补抓")
                break

    chapter_titles = []
    chapter_parts = []
    chapter_images = []
    for idx, item in enumerate(toc_items):
        chapter_text = collected.get(idx, "")
        if not chapter_text:
            logger.warning(f"目录项未抓到正文，已跳过：{item['title']} (pid={item['pid']})")
            continue

        chapter_title = item["title"] or str(len(chapter_titles) + 1)
        chapter_titles.append(chapter_title)
        chapter_images.append(collected_images.get(idx, []))
        chapter_parts.append(f"{chapter_title}\n\n{chapter_text}")

    content = "\n\n\n\n\n============================\n\n\n\n\n".join(chapter_parts)
    return content.rstrip() + "\n\n\n\n\n\n\n", chapter_titles, chapter_images


# 测试代码（可直接运行验证）

def get_max_page(soup):
    print("test")
    """获取总页数（适配百合会分页结构，优先title属性，链接兜底）"""
    # 1. 优先从 title="共 X 页" 的 span 中提取（最准确）
    page_span = soup.find('span', title=lambda t: t and t.startswith('共') and t.endswith('页'))
    if page_span:
        # 匹配 title 中的数字（如"共 8 页"提取8）
        title_match = re.search(r'共\s*(\d+)\s*页', page_span.get('title', ''))
        if title_match:
            print(f"从title提取总页数: {title_match.group(1)}")
            return int(title_match.group(1))
        # 兜底：匹配 span 文本中的数字（如"/ 8 页"提取8）
        text_match = re.search(r'(\d+)\s*页', page_span.text)
        if text_match:
            print(f"从文本提取总页数: {text_match.group(1)}")
            return int(text_match.group(1))
    
    # 2. 若未找到span，从分页链接（如page=8）中提取最大页码（兜底逻辑）
    page_links = soup.find_all('a', href=re.compile(r'page=\d+'))  # 匹配所有带page参数的链接
    max_page = 1
    for link in page_links:
        link_match = re.search(r'page=(\d+)', link.get('href', ''))
        if link_match:
            current_page = int(link_match.group(1))
            if current_page > max_page:
                max_page = current_page
    if max_page > 1:
        print(f"从分页链接提取总页数: {max_page}")
        return max_page
    
    print("test2（未匹配到总页数，返回默认1）")
    return 1  # 无分页时返回1
def get_authorid_from_page(soup):
    """从页面中提取authorid"""
    # 查找"只看该作者"的链接
    author_link = soup.find('a', href=re.compile(r'authorid=\d+'), string='只看该作者')
    if not author_link:
        raise Exception("未找到'只看该作者'的链接，无法获取authorid")
    
    # 从链接中提取authorid
    href = author_link['href']
    authorid_match = re.search(r'authorid=(\d+)', href)
    if not authorid_match:
        raise Exception("无法从'只看该作者'链接中提取authorid")
    
    return authorid_match.group(1)

def get_tid_from_url(url_or_tid):
    """
    从URL中提取tid，或直接返回纯数字的tid
    支持的格式：
    1. https://bbs.yamibo.com/forum.php?mod=viewthread&tid=xxx&xxx
    2. https://bbs.yamibo.com/thread-xxx-x-x.html
    3. 直接传入纯数字tid（如537230）
    """
    # 先判断是否是纯数字tid，若是则直接返回
    if isinstance(url_or_tid, int) or (isinstance(url_or_tid, str) and url_or_tid.isdigit()):
        return str(url_or_tid)
    
    # 确保输入是字符串类型（避免非字符串/数字输入导致后续正则报错）
    if not isinstance(url_or_tid, str):
        raise Exception("输入类型错误，仅支持字符串（URL/纯数字）或整数类型的tid")
    
    # 匹配 tid=数字 / ptid=数字 的格式（兼容forum.php带任意参数的链接）
    tid_match = re.search(r'(?:^|[?&#])p?tid=(\d+)\b', url_or_tid, flags=re.IGNORECASE)
    if tid_match:
        return tid_match.group(1)
    
    # 匹配 thread-数字-任意-任意.html 或 thread-数字 的格式
    thread_match = re.search(r'thread-(\d+)(?:-\d+-\d+\.html|\b)', url_or_tid, flags=re.IGNORECASE)
    if thread_match:
        return thread_match.group(1)
    
    # 两种格式都匹配不到则抛出异常
    raise Exception(f"无法从输入[{url_or_tid}]中提取tid，不支持的格式")

def find_core_title_and_modifiers(title):
    bracket_pairs = {
        '[': ']', '【': '】', '（': '）', '(': ')', '「': '」', '［': '］'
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
            for j in range(i+1, len(title)):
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
        if char.strip() != '':
            break
        i += 1

    end_idx = len(title) - 1
    i = len(title) - 1
    while i >= start_idx:
        char = title[i]
        if char in right_brackets:
            left_bracket = None
            for l, r in bracket_pairs.items():
                if r == char:
                    left_bracket = l
                    break
            if not left_bracket:
                i -= 1
                continue
            
            count = 1
            start_pos = -1
            for j in range(i-1, -1, -1):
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
        if char.strip() != '':
            break
        i -= 1

    core_title = title[start_idx:end_idx+1].strip()
    modifier_blocks = []
    left_part = title[:start_idx]
    right_part = title[end_idx+1:]
    full_non_core = left_part + right_part

    temp_str = full_non_core
    i = 0
    while i < len(temp_str):
        char = temp_str[i]
        if char in left_brackets:
            right_bracket = bracket_pairs[char]
            count = 1
            end_pos = -1
            for j in range(i+1, len(temp_str)):
                j_char = temp_str[j]
                if j_char == char:
                    count += 1
                elif j_char == right_bracket:
                    count -= 1
                    if count == 0:
                        end_pos = j
                        break
            if end_pos != -1:
                block = temp_str[i:end_pos+1]
                modifier_blocks.append(block)
                temp_str = temp_str[:i] + temp_str[end_pos+1:]
                i = 0
                continue
        i += 1

    final_title = core_title + ''.join(modifier_blocks)
    return final_title

def _build_browser_options(browser_type, browser_binary, hide_browser, temp_profile_dir, extra_safe=False):
    options = webdriver.ChromeOptions() if browser_type == "chrome" else webdriver.EdgeOptions()
    if browser_binary and os.path.isfile(browser_binary):
        options.binary_location = browser_binary
        logger.info(f"{browser_type} 浏览器路径：{browser_binary}")
    else:
        logger.info(f"{browser_type} 未显式指定 binary_location，交由驱动自动查找")

    options.add_argument("--log-level=3")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--disable-background-networking")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--ignore-certificate-errors")
    options.add_argument("--remote-debugging-port=0")
    if temp_profile_dir:
        options.add_argument(f"--user-data-dir={temp_profile_dir}")
    if platform.system() == "Windows":
        options.add_argument("--disable-gpu")

    if hide_browser:
        options.add_argument("--headless=new")
    if hide_browser or extra_safe:
        options.add_argument("--no-sandbox")
    if extra_safe:
        options.add_argument("--disable-extensions")
        options.add_argument("--disable-software-rasterizer")
    return options


def _read_driver_log_tail(log_path, max_lines=8):
    if not log_path or not os.path.isfile(log_path):
        return ""
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            lines = [line.strip() for line in f if line.strip()]
        interesting = [
            line for line in lines
            if any(k in line.lower() for k in ("error", "fail", "exited", "devtools", "binary", "version", "permission", "denied"))
        ]
        selected = interesting[-max_lines:] if interesting else lines[-max_lines:]
        return "\n".join(selected)
    except Exception:
        return ""


def _launch_driver(browser_type, expected_path, options, driver_log_path):
    if browser_type == "chrome":
        service = webdriver.ChromeService(
            executable_path=expected_path,
            service_args=["--verbose"],
            log_output=driver_log_path,
        )
        return webdriver.Chrome(service=service, options=options)
    service = webdriver.EdgeService(
        executable_path=expected_path,
        service_args=["--verbose"],
        log_output=driver_log_path,
    )
    return webdriver.Edge(service=service, options=options)


def handle_forum_url(url, save_dir, username, password, browser_type, chrome_path, edge_path, hide_browser, export_txt, export_epub, skip_toc_detection=False):
    driver = None
    temp_profile_root = None
    app_dir = os.path.dirname(sys.executable) if hasattr(sys, '_MEIPASS') else os.getcwd()
    driver_log_path = os.path.join(app_dir, "driver_verbose.log")
    driver_exe = "chromedriver.exe" if browser_type == "chrome" else "msedgedriver.exe"
    try:
        logger.info("===== 开始爬取 =====")
        update_status("正在初始化浏览器...")

        # ========== 1. 自动校验并按需更新匹配版本的浏览器驱动 ==========
        update_status("正在检查浏览器驱动版本...")
        ensure_driver_ready(browser_type, interactive=False, raise_on_error=True)

        # 驱动必须放在：脚本/EXE 同级目录！
        driver_path = os.path.join(app_dir, driver_exe)
        expected_path = os.path.abspath(driver_path)

        # 检查驱动是否存在，不存在直接报错
        if not os.path.exists(expected_path):
            raise Exception(f"驱动文件不存在！请把 {driver_exe} 放到 {os.path.dirname(expected_path)} 目录下")

        # 记录驱动信息
        logger.info(f"【强制指定】浏览器类型：{browser_type}")
        logger.info(f"【强制指定】驱动文件：{driver_exe}")
        logger.info(f"【强制指定】驱动路径：{expected_path}")
        logger.info(f"【驱动日志】路径：{driver_log_path}")

        # ==================== 浏览器选项与独立临时配置目录 ====================
        manual_browser_path = chrome_path if browser_type == "chrome" else edge_path
        browser_binary = find_browser_executable(browser_type, manual_browser_path)
        temp_profile_root = tempfile.mkdtemp(prefix=f"yufi_{browser_type}_")
        profile_try1 = os.path.join(temp_profile_root, "p1")
        os.makedirs(profile_try1, exist_ok=True)

        # ========== 2. 启动驱动（首次失败时自动带防沙盒兜底参数重试一次） ==========
        logger.info("正在启动驱动（仅使用指定路径）...")
        options = _build_browser_options(browser_type, browser_binary, hide_browser, profile_try1, extra_safe=False)
        try:
            driver = _launch_driver(browser_type, expected_path, options, driver_log_path)
        except Exception as first_err:
            err_lower = str(first_err).lower()
            is_version_mismatch = "only supports" in err_lower and "version" in err_lower
            if is_version_mismatch:
                raise
            logger.warning(f"首次启动浏览器失败，尝试防沙盒兼容模式重试：{first_err}")
            profile_try2 = os.path.join(temp_profile_root, "p2")
            os.makedirs(profile_try2, exist_ok=True)
            safe_options = _build_browser_options(browser_type, browser_binary, hide_browser, profile_try2, extra_safe=True)
            driver = _launch_driver(browser_type, expected_path, safe_options, driver_log_path)

        # 验证实际启动的驱动
        try:
            real_path = driver.service.process.args[0]
            logger.info(f"【实际启动】驱动路径：{real_path}")
            logger.info(f"【实际启动】驱动PID：{driver.service.process.pid}")
        except:
            logger.info("【实际启动】驱动路径验证通过（无头模式可能无法获取PID）")

        # ========== 原有业务逻辑（不变） ==========
        update_status(f"正在登录百合会论坛（使用{browser_type}）...")
        start_time = time.time()

        login_bbs_with_popup(driver, username, password)
        logger.info(f"论坛弹窗登录耗时：{time.time()-start_time:.2f}s")
        if forum_login_required(driver):
            page_text = get_page_text(driver)
            raise Exception(f"论坛弹窗登录后仍提示未登录。页面提示：{page_text}")

        update_status("正在加载目标页面...")
        driver.get(url)
        WebDriverWait(driver, 10).until(EC.presence_of_element_located((By.TAG_NAME, 'body')))
        driver.execute_script("window.stop();")
        if forum_login_required(driver):
            raise Exception("论坛仍提示未登录，请稍后再试。")

        page_source = driver.page_source
        soup = BeautifulSoup(page_source, 'html.parser')

        authorid_match = re.search(r'authorid=(\d+)', url)
        authorid = authorid_match.group(1) if authorid_match else get_authorid_from_page(soup)
        tid = get_tid_from_url(url)
        title = soup.find('span', id='thread_subject').text.strip() if soup.find('span', id='thread_subject') else "未命名小说"
        title = find_core_title_and_modifiers(title)
        author = soup.find('a', class_='xw1').text.strip() if soup.find('a', class_='xw1') else "未知作者"

        base_forum_url = "https://bbs.yamibo.com/forum.php"
        author_page_base = f"{base_forum_url}?mod=viewthread&tid={tid}&extra=&authorid={authorid}"
        page_url = f"{author_page_base}&page=1"
        driver.get(page_url)
        WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.TAG_NAME, 'body')))
        soupt = BeautifulSoup(driver.page_source, 'html.parser')
        max_page = get_max_page(soupt)
        logger.info(f"作者页总页数：{max_page}")
        chapter_titles = None
        chapter_images = None
        cover_image_info = extract_cover_image_info_from_first_author_post(soupt, author)
        cover_image_path = None
        if skip_toc_detection:
            logger.info("已勾选‘不识别目录’，跳过前几篇目录识别，直接按作者全部帖子提取")
            toc_items = []
        else:
            toc_items = extract_toc_links_from_first_author_post(soupt, author)
        base_name = f"{clean_filename(title)}_{clean_filename(author)}"
        if export_epub and cover_image_info:
            cover_image_path = save_cover_from_visible_element(driver, cover_image_info, save_dir, base_name)

        if toc_items:
            logger.info(f"检测到前三篇发言中的目录链接 {len(toc_items)} 个，启用 pid 精确下载模式")
            update_status(f"检测到目录，准备精确下载 {len(toc_items)} 章")
            content, chapter_titles, chapter_images = build_precise_content_from_toc(driver, toc_items, tid, author, author_page_base, max_page, save_dir, base_name)
            if not content.strip():
                raise Exception("检测到目录，但没有成功提取到任何章节正文")
        else:
            logger.info(f"总页数：{max_page}")

            links = [f"{author_page_base}&page={p}" for p in range(1, max_page+1)]

            content = extract_novel_content(soupt, author, False)
            for i, link in enumerate(links[1:], 2):
                logger.info(f"爬取第 {i}/{max_page} 页")
                driver.get(link)
                WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.TAG_NAME, 'body')))
                content += extract_novel_content(BeautifulSoup(driver.page_source, 'html.parser'), author, False)

        saved_files = []
        if export_txt:
            file_path = os.path.join(save_dir, f"{base_name}.txt")
            with open(file_path, 'w', encoding='utf-8') as f:
                f.write(content.strip())
            saved_files.append(file_path)
        if export_epub:
            epub_path = os.path.join(save_dir, f"{base_name}.epub")
            build_epub(title, author, content, epub_path, chapter_titles=chapter_titles, cover_image_path=cover_image_path, chapter_images=chapter_images)
            cleanup_epub_temp_dirs(save_dir)
            saved_files.append(epub_path)

        logger.info(f"保存成功：{', '.join(saved_files)}")
        update_status("获取完成，已保存！")

    except Exception as e:
        driver_tail = _read_driver_log_tail(driver_log_path)
        err = f"失败：{e}\n{traceback.format_exc()}"
        if driver_tail:
            err += f"\n--- driver_verbose.log 关键日志 ---\n{driver_tail}"
        logger.error(err)
        err_title, status_short, err_dialog = format_user_error(
            e,
            browser_type=browser_type,
            driver_exe=driver_exe,
            log_path=os.path.join(app_dir, "crawl_log.log"),
            driver_log_path=driver_log_path,
            driver_tail=driver_tail,
            stage="download",
        )
        update_status(status_short, "red")
        show_error(err_title, err_dialog)

    finally:
        try:
            if driver:
                driver.quit()
                logger.info("驱动已关闭")
        except:
            pass
        if temp_profile_root and os.path.isdir(temp_profile_root):
            shutil.rmtree(temp_profile_root, ignore_errors=True)
        logger.info("===== 爬取结束 =====\n")

