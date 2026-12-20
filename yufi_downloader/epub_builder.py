import html
import mimetypes
import os
import re
import xml.etree.ElementTree as ET
import zipfile

from .text_cleaner import dedupe_chapter_title_and_body
from .utils import clean_filename


def extract_existing_epub_assets(epub_path, temp_dir, expected_count=None):
    """从已有本地 EPUB 中无损提取旧章节文本、旧章插图与封面，供增量追更零网络复用。

    返回 {"chapters": [...], "cover_path": str|None}；若结构不匹配则返回 None。
    """
    if not epub_path or not os.path.isfile(epub_path):
        return None
    try:
        with zipfile.ZipFile(epub_path, "r") as zf:
            names = zf.namelist()
            chap_entries = []
            for name in names:
                m = re.match(r"^OEBPS/Text/chap(\d+)\.xhtml$", name)
                if m:
                    chap_entries.append((int(m.group(1)), name))
            chap_entries.sort(key=lambda x: x[0])

            if expected_count is not None and len(chap_entries) != int(expected_count):
                return None

            os.makedirs(temp_dir, exist_ok=True)

            # 提取封面图（如有）
            cover_path = None
            for name in names:
                if re.match(r"^OEBPS/Images/cover\.[^/]+$", name, re.IGNORECASE):
                    dst = os.path.join(temp_dir, os.path.basename(name))
                    with open(dst, "wb") as out_f:
                        out_f.write(zf.read(name))
                    cover_path = dst
                    break

            chapters = []
            for _, xhtml_name in chap_entries:
                root = ET.fromstring(zf.read(xhtml_name))
                title = ""
                body_lines = []
                img_paths = []
                body_el = None
                for el in root.iter():
                    if el.tag.endswith("}body") or el.tag == "body":
                        body_el = el
                        break
                if body_el is not None:
                    for child in list(body_el):
                        tag = child.tag.split("}", 1)[-1]
                        if tag == "h1" and not title:
                            title = "".join(child.itertext()).strip()
                        elif tag == "p":
                            cls = child.get("class") or ""
                            if "chapter-image" in cls:
                                for sub in child.iter():
                                    if sub.tag.split("}", 1)[-1] == "img":
                                        src = (sub.get("src") or "").replace("\\", "/")
                                        img_base = os.path.basename(src)
                                        zip_img = f"OEBPS/Images/{img_base}"
                                        if img_base and zip_img in names:
                                            dst = os.path.join(temp_dir, img_base)
                                            if not os.path.exists(dst):
                                                with open(dst, "wb") as out_f:
                                                    out_f.write(zf.read(zip_img))
                                            img_paths.append(dst)
                            else:
                                txt_line = "".join(child.itertext())
                                if "blank" in cls or txt_line.strip() in ("", "\xa0"):
                                    body_lines.append("")
                                else:
                                    body_lines.append(txt_line.rstrip())

                # 若标题是全楼层兜底生成的「第 N 节」，还原为空标题以便 TXT 不硬塞假标题
                if re.match(r"^第\s*\d+\s*节$", title):
                    title = ""
                chapters.append({
                    "title": title,
                    "body": "\n".join(body_lines).strip(),
                    "images": img_paths,
                })

            return {
                "chapters": chapters,
                "cover_path": cover_path,
            }
    except Exception:
        return None


def split_text_for_epub(content):
    content = (content or "").strip()
    if not content:
        return []

    parts = [part.strip() for part in re.split(r"\n+\s*={5,}\s*\n+", content) if part.strip()]
    return parts or [content]


def _normalize_epub_chapters(chapters, content, chapter_titles, chapter_images):
    """统一将结构化章节列表（或兼容旧版的纯文本 content）规范为 EPUB 章节项列表。"""
    normalized = []
    if chapters is not None:
        for idx, ch in enumerate(chapters, 1):
            raw_title = (ch.get("title") or "").strip()
            raw_body = (ch.get("body") or "").strip()
            imgs = list(ch.get("images") or [])
            if not raw_title and not raw_body and not imgs:
                continue
            if raw_title and raw_body:
                title, body = dedupe_chapter_title_and_body(raw_title, raw_body)
            else:
                title, body = raw_title, raw_body
            normalized.append({
                "title": title or f"第 {idx} 节",
                "body": body,
                "images": imgs,
            })
        return normalized

    # 兼容旧调用：从拼接字符串拆章
    raw_parts = split_text_for_epub(content)
    titles = chapter_titles or []
    images = chapter_images or []
    for idx, part in enumerate(raw_parts, 1):
        raw_title = titles[idx - 1] if idx - 1 < len(titles) and titles[idx - 1] else ""
        if raw_title:
            title, body = dedupe_chapter_title_and_body(raw_title, part)
        else:
            title, body = f"第 {idx} 节", part
        normalized.append({
            "title": title or f"第 {idx} 节",
            "body": body,
            "images": list(images[idx - 1]) if idx - 1 < len(images) else [],
        })
    return normalized


def build_epub(
    book_title,
    author,
    content=None,
    output_path="",
    chapter_titles=None,
    cover_image_path=None,
    chapter_images=None,
    chapters=None,
):
    structured_chapters = _normalize_epub_chapters(chapters, content, chapter_titles, chapter_images)
    if not structured_chapters:
        raise ValueError("EPUB内容为空")

    def esc(text):
        return html.escape(text or "")

    book_title = (book_title or "").strip() or "未命名小说"
    author = (author or "").strip() or "未知作者"
    chapter_items = []
    nav_items = []
    manifest_items = []
    spine_items = []
    cover_items = []
    cover_spine = []
    cover_files = []
    image_files = []

    if cover_image_path and os.path.exists(cover_image_path):
        cover_ext = os.path.splitext(cover_image_path)[1].lower() or ".jpg"
        cover_media_type = mimetypes.guess_type(cover_image_path)[0] or "image/jpeg"
        cover_image_name = f"cover{cover_ext}"
        cover_items.extend([
            f'<item id="cover-image" href="Images/{cover_image_name}" media-type="{cover_media_type}" properties="cover-image"/>',
            '<item id="cover" href="cover.xhtml" media-type="application/xhtml+xml"/>',
        ])
        cover_spine.append('<itemref idref="cover"/>')
        cover_xhtml = "\n".join([
            '<?xml version="1.0" encoding="utf-8"?>',
            '<html xmlns="http://www.w3.org/1999/xhtml">',
            '<head><meta charset="utf-8"/><title>封面</title></head>',
            '<body style="margin:0;text-align:center;">',
            f'<img src="Images/{cover_image_name}" alt="{esc(book_title)}" style="max-width:100%;height:auto;"/>',
            '</body>',
            '</html>',
        ])
        cover_files.append(("OEBPS/cover.xhtml", cover_xhtml, False))
        cover_files.append((f"OEBPS/Images/{cover_image_name}", cover_image_path, True))

    for idx, ch in enumerate(structured_chapters, 1):
        chapter_id = f"chap{idx}"
        chapter_title = ch["title"]
        lines = ch["body"].splitlines() if ch["body"] else []

        body_lines = []
        for line in lines:
            if line.strip():
                body_lines.append(f"<p>{esc(line)}</p>")
            else:
                body_lines.append('<p class="blank">&#160;</p>')

        image_lines = []
        for image_idx, image_path in enumerate(ch["images"], 1):
            if not image_path or not os.path.exists(image_path):
                continue
            image_ext = os.path.splitext(image_path)[1].lower() or ".png"
            image_media_type = mimetypes.guess_type(image_path)[0] or "image/png"
            image_name = f"chap{idx}_img{image_idx}{image_ext}"
            image_id = f"chap{idx}_img{image_idx}"
            manifest_items.append(f'<item id="{image_id}" href="Images/{image_name}" media-type="{image_media_type}"/>')
            image_files.append((f"OEBPS/Images/{image_name}", image_path))
            image_lines.append(f'<p class="chapter-image"><img src="../Images/{image_name}" alt="{esc(chapter_title)}"/></p>')

        chapter_xhtml = "\n".join([
            '<?xml version="1.0" encoding="utf-8"?>',
            '<html xmlns="http://www.w3.org/1999/xhtml">',
            '<head>',
            '<meta charset="utf-8"/>',
            f"<title>{esc(chapter_title)}</title>",
            '<link rel="stylesheet" type="text/css" href="../styles.css"/>',
            '</head>',
            '<body>',
            f"<h1>{esc(chapter_title)}</h1>",
            *body_lines,
            *image_lines,
            '</body>',
            '</html>',
        ])
        chapter_items.append((f"OEBPS/Text/{chapter_id}.xhtml", chapter_xhtml))
        nav_items.append(f'<li><a href="Text/{chapter_id}.xhtml">{esc(chapter_title)}</a></li>')
        manifest_items.append(f'<item id="{chapter_id}" href="Text/{chapter_id}.xhtml" media-type="application/xhtml+xml"/>')
        spine_items.append(f'<itemref idref="{chapter_id}"/>')

    nav_xhtml = "\n".join([
        '<?xml version="1.0" encoding="utf-8"?>',
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">',
        '<head><meta charset="utf-8"/><title>目录</title></head>',
        '<body>',
        f"<h1>{esc(book_title)}</h1>",
        '<nav epub:type="toc" id="toc"><ol>',
        *nav_items,
        '</ol></nav>',
        '</body>',
        '</html>',
    ])

    toc_xhtml = "\n".join([
        '<?xml version="1.0" encoding="utf-8"?>',
        '<html xmlns="http://www.w3.org/1999/xhtml">',
        '<head><meta charset="utf-8"/><title>目录</title><link rel="stylesheet" type="text/css" href="styles.css"/></head>',
        '<body>',
        '<div class="toc-page">',
        f'<h1 class="toc-title">{esc(book_title)}</h1>',
        '<div class="toc">',
        '<ol>',
        *[
            f'<li><a href="Text/chap{idx}.xhtml">{esc(ch["title"])}</a></li>'
            for idx, ch in enumerate(structured_chapters, 1)
        ],
        '</ol>',
        '</div>',
        '</div>',
        '</body>',
        '</html>',
    ])

    ncx_items = [
        '<navPoint id="navpoint-toc" playOrder="1">',
        '<navLabel><text>目录</text></navLabel>',
        '<content src="toc.xhtml"/>',
        '</navPoint>',
    ]
    for idx, ch in enumerate(structured_chapters, 1):
        ncx_items.extend([
            f'<navPoint id="navpoint-{idx}" playOrder="{idx + 1}">',
            f'<navLabel><text>{esc(ch["title"])}</text></navLabel>',
            f'<content src="Text/chap{idx}.xhtml"/>',
            '</navPoint>',
        ])

    toc_ncx = "\n".join([
        '<?xml version="1.0" encoding="utf-8"?>',
        '<!DOCTYPE ncx PUBLIC "-//NISO//DTD ncx 2005-1//EN" "http://www.daisy.org/z3986/2005/ncx-2005-1.dtd">',
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">',
        '<head>',
        f'<meta name="dtb:uid" content="yamibo-{esc(clean_filename(book_title))}"/>',
        '<meta name="dtb:depth" content="1"/>',
        '<meta name="dtb:totalPageCount" content="0"/>',
        '<meta name="dtb:maxPageNumber" content="0"/>',
        '</head>',
        f'<docTitle><text>{esc(book_title)}</text></docTitle>',
        '<navMap>',
        *ncx_items,
        '</navMap>',
        '</ncx>',
    ])

    content_opf = "\n".join([
        '<?xml version="1.0" encoding="utf-8"?>',
        '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid" version="3.0" xml:lang="zh-CN">',
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">',
        f'<dc:identifier id="bookid">yamibo-{esc(clean_filename(book_title))}</dc:identifier>',
        f'<dc:title>{esc(book_title)}</dc:title>',
        f'<dc:creator>{esc(author)}</dc:creator>',
        '<dc:language>zh-CN</dc:language>',
        '<meta name="cover" content="cover-image"/>' if cover_items else '',
        '</metadata>',
        '<manifest>',
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '<item id="tocpage" href="toc.xhtml" media-type="application/xhtml+xml"/>',
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="css" href="styles.css" media-type="text/css"/>',
        *cover_items,
        *manifest_items,
        '</manifest>',
        '<spine toc="ncx">',
        *cover_spine,
        '<itemref idref="tocpage"/>',
        *spine_items,
        '</spine>',
        '</package>',
    ])

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as epub:
        epub.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        epub.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
            '</rootfiles></container>',
        )
        epub.writestr("OEBPS/content.opf", content_opf)
        epub.writestr("OEBPS/toc.xhtml", toc_xhtml)
        epub.writestr("OEBPS/toc.ncx", toc_ncx)
        epub.writestr("OEBPS/nav.xhtml", nav_xhtml)
        epub.writestr(
            "OEBPS/styles.css",
            "body{line-height:1.75;font-family:serif;}h1{font-size:1.25em;margin:0.6em 0 1em 0;}"
            "p{margin:0 0 0.75em 0;}p.blank{margin:0.4em 0;height:0.6em;}"
            "img{max-width:100%;height:auto;}.chapter-image{text-align:center;margin:1em 0;}"
            ".toc-page{max-width:600px;margin:0 auto;padding:0.3em 1em 1em 1em;}"
            ".toc-title{text-align:center;font-size:1.4em;margin:1em 0;border-bottom:2px solid #333;padding-bottom:0.5em;}"
            ".toc ol{list-style:none;padding:0;margin:0;}.toc li{margin:0.3em 0;}"
            ".toc a{display:block;text-decoration:none;color:#333;padding:0.2em 0;}",
        )
        for item_path, item_source, is_file in cover_files:
            if is_file:
                epub.write(item_source, item_path)
            else:
                epub.writestr(item_path, item_source)
        for item_path, item_source in image_files:
            epub.write(item_source, item_path)
        for item_path, item_content in chapter_items:
            epub.writestr(item_path, item_content)
