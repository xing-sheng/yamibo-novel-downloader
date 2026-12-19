import html
import mimetypes
import os
import re
import zipfile

from .utils import clean_filename

def split_text_for_epub(content):
    content = (content or "").strip()
    if not content:
        return []

    parts = [part.strip() for part in re.split(r"\n+\s*={5,}\s*\n+", content) if part.strip()]
    return parts or [content]

def build_epub(book_title, author, content, output_path, chapter_titles=None, cover_image_path=None, chapter_images=None):
    chapters = split_text_for_epub(content)
    if not chapters:
        raise ValueError("EPUB内容为空")

    def esc(text):
        return html.escape(text or "")

    book_title = book_title or "未命名小说"
    author = author or "未知作者"
    chapter_items = []
    nav_items = []
    manifest_items = []
    spine_items = []
    chapter_titles = chapter_titles or []
    chapter_images = chapter_images or []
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

    for idx, chapter_text in enumerate(chapters, 1):
        chapter_id = f"chap{idx}"
        lines = chapter_text.splitlines()
        chapter_title = chapter_titles[idx - 1] if idx - 1 < len(chapter_titles) and chapter_titles[idx - 1] else str(idx)
        if chapter_titles and lines and lines[0].strip() == chapter_title:
            lines = lines[1:]
            if lines and not lines[0].strip():
                lines = lines[1:]
        body_lines = []
        for line in lines:
            body_lines.append(f"<p>{esc(line)}</p>" if line.strip() else "<p>&#160;</p>")

        image_lines = []
        for image_idx, image_path in enumerate(chapter_images[idx - 1] if idx - 1 < len(chapter_images) else [], 1):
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
            f'<li><a href="Text/chap{idx}.xhtml">{esc(chapter_titles[idx - 1] if idx - 1 < len(chapter_titles) and chapter_titles[idx - 1] else str(idx))}</a></li>'
            for idx in range(1, len(chapters) + 1)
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
    for idx in range(1, len(chapters) + 1):
        chapter_title = chapter_titles[idx - 1] if idx - 1 < len(chapter_titles) and chapter_titles[idx - 1] else str(idx)
        ncx_items.extend([
            f'<navPoint id="navpoint-{idx}" playOrder="{idx + 1}">',
            f'<navLabel><text>{esc(chapter_title)}</text></navLabel>',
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
        epub.writestr("OEBPS/styles.css", "body{line-height:1.7;font-family:serif;}p{margin:0 0 0.8em 0;}img{max-width:100%;height:auto;}.chapter-image{text-align:center;margin:1em 0;}.toc-page{max-width:600px;margin:0 auto;padding:0.3em 1em 1em 1em;}.toc-title{text-align:center;font-size:1.4em;margin:1em 0;border-bottom:2px solid #333;padding-bottom:0.5em;}.toc ol{list-style:none;padding:0;margin:0;}.toc li{margin:0.3em 0;}.toc a{display:block;text-decoration:none;color:#333;padding:0.2em 0;}")
        for item_path, item_source, is_file in cover_files:
            if is_file:
                epub.write(item_source, item_path)
            else:
                epub.writestr(item_path, item_source)
        for item_path, item_source in image_files:
            epub.write(item_source, item_path)
        for item_path, item_content in chapter_items:
            epub.writestr(item_path, item_content)
