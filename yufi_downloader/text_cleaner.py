from difflib import SequenceMatcher
import os
import re
from bs4 import Comment, NavigableString, Tag

TXT_CHAPTER_SEPARATOR = "\n\n\n────────  ❀  ────────\n\n\n"
_TXT_SPLIT_RE = re.compile(
    r"\n{2,}(?:────────\s+❀\s+────────|─{3,}|={20,})\n{2,}"
)

CHAPTER_TITLE_HINT_RE = re.compile(
    r"(第\s*[0-9零一二三四五六七八九十百千万两]+\s*[章话节回卷篇幕部]"
    r"|chapter\s*\d+|episode\s*\d+|\bep\.?\s*\d+"
    r"|^\s*[【\[\(（]?\d{1,3}[】\]\)）\.、:：\s]"
    r"|序章|序幕|楔子|引子|终章|尾声|番外|后记)",
    re.IGNORECASE,
)

_BLOCK_TAGS = frozenset({
    "p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6",
    "blockquote", "pre", "tr", "section", "article", "header", "footer",
    "table", "dl", "dt", "dd", "hr",
})

_SKIP_TAGS = frozenset({"script", "style", "noscript", "iframe", "object"})

_CN_DIGIT_MAP = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNIT_MAP = {"十": 10, "百": 100, "千": 1000}


def _cn_num_to_arabic(cn_str):
    if not cn_str:
        return ""
    if cn_str.isdigit():
        return str(int(cn_str))
    # 纯逐位数字（如 一零二）
    if all(ch in _CN_DIGIT_MAP for ch in cn_str):
        return str(int("".join(str(_CN_DIGIT_MAP[ch]) for ch in cn_str)))
    total = 0
    num = 0
    for ch in cn_str:
        if ch in _CN_DIGIT_MAP:
            num = _CN_DIGIT_MAP[ch]
        elif ch in _CN_UNIT_MAP:
            unit = _CN_UNIT_MAP[ch]
            if num == 0:
                num = 1
            total += num * unit
            num = 0
        else:
            return cn_str
    total += num
    return str(total) if total > 0 or "零" in cn_str or "〇" in cn_str else cn_str


def normalize_for_title_match(text):
    """将章节标题归一化以便比对：统一中文数字章节号、去掉全半角空白与标点括号。"""
    s = (text or "").strip().lower()
    if not s:
        return ""
    # 把「第一章」「第十二话」等统一为「第1章」「第12话」
    s = re.sub(
        r"第\s*([0-9零〇一二三四五六七八九十百千两]+)\s*([章话节回卷篇幕部])",
        lambda m: f"第{_cn_num_to_arabic(m.group(1))}{m.group(2)}",
        s,
    )
    # 去掉空白、标点与常见装饰括号（含中文省略号 …）
    s = re.sub(r"[\s\u3000【】\[\]（）()《》<>「」『』:：、，,。.·…—\-_~～!！?？\'\"“”‘’*★☆·•]+", "", s)
    return s


def normalize_text_whitespace(text):
    """规范化正文空白：清理 &nbsp;/零宽字符、行尾空白，并把 3 个及以上连续换行压缩为 1 个空行。"""
    if not text:
        return ""
    s = text.replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("\xa0", " ").replace("\u200b", "").replace("\ufeff", "")
    lines = [line.rstrip(" \t") for line in s.split("\n")]
    lines = ["" if not line.strip() else line for line in lines]
    s = "\n".join(lines)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


class _StopTraversal(Exception):
    pass


def _is_trailing_br_in_block(tag):
    """判断 <br> 是否只是非空 <p>/<div> 末尾由富文本编辑器自动附带的占位换行。"""
    parent = tag.parent
    if not parent or parent.name not in ("p", "div", "li"):
        return False
    # 检查后面是否还有实质内容
    sib = tag.next_sibling
    while sib is not None:
        if isinstance(sib, NavigableString):
            if sib.strip():
                return False
        elif isinstance(sib, Tag):
            return False
        sib = sib.next_sibling
    # 检查前面是否有实质内容（如果是空的 <p><br/></p>，保留这个 <br> 作为空行！）
    prev = tag.previous_sibling
    while prev is not None:
        if isinstance(prev, NavigableString):
            if prev.strip():
                return True
        elif isinstance(prev, Tag):
            if prev.name == "br":
                return False
            if prev.get_text(strip=True):
                return True
        prev = prev.previous_sibling
    return False


def extract_clean_html_text(container, stop_on_cm=False):
    """按 HTML 块级/内联语义提取纯净正文：内联样式标签（font/strong/span/i/u 等）不再把句子硬拆成多行。"""
    if container is None:
        return ""

    chunks = []

    def ensure_newline():
        if chunks and not chunks[-1].endswith("\n"):
            chunks.append("\n")

    def walk(node, in_pre=False):
        if isinstance(node, Comment):
            return
        if isinstance(node, NavigableString):
            raw = str(node)
            if not raw:
                return
            if in_pre:
                chunks.append(raw)
                return
            # HTML 普通流中的原始换行是源码排版空白，非真正的段落换行
            cleaned = re.sub(r"[\r\n]+", " ", raw)
            if not cleaned.strip():
                # 保留两个英文词之间的单个空格，避免粘连，但不往行首塞空白
                if chunks and chunks[-1] and not chunks[-1].endswith(("\n", " ", "\t")):
                    if re.search(r"[A-Za-z0-9]$", chunks[-1]):
                        chunks.append(" ")
                return
            # 清理行首由源码缩进带来的多余普通空格（保留全角缩进 \u3000）
            if not chunks or chunks[-1].endswith("\n"):
                cleaned = cleaned.lstrip(" \t")
            chunks.append(cleaned)
            return

        if not isinstance(node, Tag):
            return

        tag_name = (node.name or "").lower()
        if tag_name in _SKIP_TAGS:
            return
        if stop_on_cm and tag_name == "div" and "cm" in (node.get("class") or []):
            raise _StopTraversal()

        if tag_name == "br":
            if not _is_trailing_br_in_block(node):
                chunks.append("\n")
            return

        if tag_name == "hr":
            ensure_newline()
            chunks.append("\n")
            return

        is_block = tag_name in _BLOCK_TAGS
        if is_block:
            ensure_newline()

        child_pre = in_pre or (tag_name == "pre")
        for child in node.children:
            walk(child, in_pre=child_pre)

        if is_block:
            ensure_newline()

    try:
        for child in container.children:
            walk(child, in_pre=False)
    except _StopTraversal:
        pass

    return normalize_text_whitespace("".join(chunks))


def strip_forum_post_noise(content_td, strip_toc_links=False):
    """安全清理 Discuz 楼层中的引用回复块、点评区、图片附件与编辑记录（绝不误删父容器）。"""
    if content_td is None:
        return

    # 1. 清理所有 div.quote（使用 find_all 避免第 2 个起漏网，且直接 decompose 自身绝不删 parent）
    for quote in list(content_td.find_all("div", class_="quote")):
        quote.decompose()

    # 2. 清理独立 blockquote 引用块（含「发表于 20xx」或 findpost 引用头）
    for bq in list(content_td.find_all("blockquote")):
        bq_text = bq.get_text(" ", strip=True)
        if re.search(r"发表于\s*20\d{2}-\d{1,2}-\d{1,2}", bq_text):
            bq.decompose()
            continue
        if bq.find("a", href=re.compile(r"goto=findpost")) and len(bq_text) <= 400:
            bq.decompose()

    # 3. 清理点评区及其后续尾巴、图片、附件弹窗、编辑时间与脚本样式
    first_cm = content_td.find("div", class_="cm")
    if first_cm is not None:
        for sib in list(first_cm.next_siblings):
            if isinstance(sib, Tag):
                sib.decompose()
            else:
                sib.extract()
        first_cm.decompose()
    for pstatus in list(content_td.find_all("i", class_="pstatus")):
        pstatus.decompose()
    for tag in list(content_td.find_all(["img", "ignore_js_op", "script", "style"])):
        tag.decompose()

    # 4. 清理目录链接（当 1 楼同时含目录与独立正文时）
    if strip_toc_links:
        for tindex_div in list(content_td.find_all("div", class_="tindex")):
            tindex_div.decompose()
        for a_tag in list(content_td.find_all("a", href=re.compile(r"goto=findpost"))):
            a_tag.decompose()


_PROSE_START_CHARS = ("(", "（", "“", "”", '"', "‘", "’", "「", "『", "——", "…")
_PROSE_END_CHARS = ("。", "？", "?", "……", "...")


def _looks_like_prose_sentence(line):
    s = (line or "").strip()
    if not s:
        return True
    # 括号/引号开头的作者注或人物对话（如「（第一章先塑造主角……）」「“姐姐！”」）
    # 例外：整行刚好被一对装饰括号包住且很短的标题（如「序章」、【第一章】）
    if s.startswith(("「", "『", "【", "[")) and s.endswith(("」", "』", "】", "]")) and len(s) <= 32:
        inner = s[1:-1]
        if not any(p in inner for p in ("。", "！", "？", "，", "“", "”")):
            return False
    if s.startswith(_PROSE_START_CHARS):
        return True
    if s.endswith(_PROSE_END_CHARS) and not CHAPTER_TITLE_HINT_RE.match(s):
        return True
    return False


_CHAP_PREFIX_RE = re.compile(r"^(?:第\d+[章话节回卷篇幕部]|番外\d*|序章|序幕|终章|尾声|后记|间章|外传)")


def _strip_chap_prefix(norm_s):
    return _CHAP_PREFIX_RE.sub("", norm_s, count=1)


def dedupe_chapter_title_and_body(title, body):
    """逐章智能标题去重（TXT 与 EPUB 共用）：
    - 目录标题与正文首行等价 → 去掉正文首行，只留 1 个标题
    - 正文首行是更完整的标题（含新站目录被「…」截断、或目录写「第一章」正文写「第一章：初遇」）→ 升级为完整标题并去重
    - 目录标题比正文首行更完整（如目录写「第1话 做好觉悟吧」，正文首行只写「1」或「第1话」）→ 保留目录标题并去掉正文首行短号
    - 同章号仅差 1-2 字错别字（如「第1章 困在回忆闪帧（上）」vs「第一章 困在记忆闪帧 上」）→ 视为重复标题并去重
    - 正文首行是正常剧情/对话/作者注 → 原样保留
    """
    clean_title = re.sub(r"\s+", " ", (title or "")).strip()
    clean_body = normalize_text_whitespace(body)
    if not clean_title or not clean_body:
        return clean_title, clean_body

    lines = clean_body.split("\n")
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first_idx is None:
        return clean_title, ""

    first_line = lines[first_idx].strip()
    rest_lines = lines[first_idx + 1:]
    # 至少还有正文内容时才剥离首行，避免整章只有一行被剥空
    rest_text = "\n".join(rest_lines).strip()
    if not rest_text:
        return clean_title, clean_body

    n_toc = normalize_for_title_match(clean_title)
    n_body = normalize_for_title_match(first_line)
    if not n_toc or not n_body:
        return clean_title, clean_body

    # 1. 完全等价（忽略空格/全半角/标点/中阿数字差异，如「序章」vs「「序章」」、「第一章」vs「第1章」）
    if n_toc == n_body and len(first_line) <= 65:
        return clean_title, rest_text

    # 以下包含/近似关系需要避开对话、作者注与陈述句首行
    if _looks_like_prose_sentence(first_line):
        return clean_title, clean_body

    # 2. 正文首行包含目录标题且更完整（如目录「第一章」，正文首行「第一章 初遇」）
    if len(first_line) <= 50 and len(n_toc) >= 2 and n_body.startswith(n_toc) and len(n_body) > len(n_toc):
        return first_line, rest_text

    # 2b. 目录带「第X章/番外」前缀且长标题被截断，或正文只重复了副标题（如「番外 红茶与小姐」vs「红茶与小姐」）
    toc_tail = _strip_chap_prefix(n_toc)
    body_tail = _strip_chap_prefix(n_body)
    if len(first_line) <= 60 and len(toc_tail) >= 3 and (body_tail.startswith(toc_tail) or n_body.startswith(toc_tail)):
        return (first_line if len(n_body) > len(toc_tail) else clean_title), rest_text

    # 3. 目录标题包含正文首行且更完整（如目录「第1话 做好觉悟吧」，正文首行只写「第1话」或「1」）
    if len(first_line) <= 30 and len(n_toc) > len(n_body):
        if n_toc.startswith(n_body) and (len(n_body) >= 2 or first_line.isdigit()):
            return clean_title, rest_text
        if CHAPTER_TITLE_HINT_RE.match(first_line) and n_body in n_toc:
            return clean_title, rest_text

    # 4. 同章号微差异去重（如作者目录写「第1章 困在回忆闪帧（上）」，正文写「第一章 困在记忆闪帧 上」）
    m_toc = _CHAP_PREFIX_RE.match(n_toc)
    m_body = _CHAP_PREFIX_RE.match(n_body)
    if (
        len(first_line) <= 50
        and m_toc
        and m_body
        and m_toc.group(0) == m_body.group(0)
        and SequenceMatcher(None, n_toc, n_body).ratio() >= 0.72
    ):
        return clean_title, rest_text

    return clean_title, clean_body


def infer_post_title_and_body(h2_title, raw_body):
    """无目录/全楼层模式下，为单层楼尝试提取真实章节标题（不捏造假标题）。"""
    clean_body = normalize_text_whitespace(raw_body)
    clean_h2 = re.sub(r"\s+", " ", (h2_title or "")).strip()
    if clean_h2:
        return dedupe_chapter_title_and_body(clean_h2, clean_body)

    if not clean_body:
        return "", ""

    lines = clean_body.split("\n")
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first_idx is None:
        return "", ""

    first_line = lines[first_idx].strip()
    rest_text = "\n".join(lines[first_idx + 1:]).strip()
    if (
        rest_text
        and len(first_line) <= 45
        and not _looks_like_prose_sentence(first_line)
        and CHAPTER_TITLE_HINT_RE.match(first_line)
    ):
        return first_line, rest_text
    return "", clean_body


def format_novel_txt(book_title, author, chapters):
    """将结构化章节列表排版为干净的 TXT 文本（含极简书头与轻量化章节分隔）。"""
    header_lines = []
    clean_book = (book_title or "").strip()
    clean_author = (author or "").strip()
    if clean_book:
        header_lines.append(f"《{clean_book}》")
    if clean_author:
        header_lines.append(f"作者：{clean_author}")

    parts = []
    for ch in chapters or []:
        title = (ch.get("title") or "").strip()
        body = (ch.get("body") or "").strip()
        if not title and not body:
            continue
        if title and body:
            parts.append(f"{title}\n\n{body}")
        elif title:
            parts.append(title)
        else:
            parts.append(body)

    body_text = TXT_CHAPTER_SEPARATOR.join(parts)
    if header_lines and body_text:
        return "\n".join(header_lines) + "\n\n\n" + body_text + "\n"
    if header_lines:
        return "\n".join(header_lines) + "\n"
    return (body_text + "\n") if body_text else ""


def parse_chapters_from_txt(txt_path, expected_count=None):
    """从已有本地 TXT 文件无损还原结构化章节列表，供增量追更复用旧章节。

    若文件不存在或还原出的章节数与 expected_count 不一致，返回 None 以触发安全全量兜底。
    """
    if not txt_path or not os.path.isfile(txt_path):
        return None
    try:
        with open(txt_path, "r", encoding="utf-8") as f:
            raw = f.read()
    except OSError:
        return None

    text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return None

    # 剥离极简书头：《书名》\n[作者：xxx]\n\n\n
    m_hdr = re.match(r"^《[^\n]+》(?:\n作者：[^\n]+)?\n{3,}", text)
    if m_hdr:
        text = text[m_hdr.end():]

    parts = [p.strip() for p in _TXT_SPLIT_RE.split(text) if p.strip()]
    if expected_count is not None and len(parts) != int(expected_count):
        return None

    chapters = []
    for part in parts:
        if "\n\n" in part:
            first, rest = part.split("\n\n", 1)
            first_clean = first.strip()
            if first_clean and "\n" not in first_clean and len(first_clean) <= 85:
                chapters.append({"title": first_clean, "body": rest.strip(), "images": []})
                continue
        chapters.append({"title": "", "body": part, "images": []})

    return chapters
