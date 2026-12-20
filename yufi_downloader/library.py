import ctypes
from ctypes import wintypes
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time

from .epub_builder import extract_existing_epub_assets
from .text_cleaner import parse_chapters_from_txt
from .utils import get_data_file_path

logger = logging.getLogger(__name__)

LIBRARY_FILE = "library.json"
BOOK_EXTENSIONS = {".txt", ".epub"}
IGNORED_DIRS = {"_epub_covers", "_epub_images", "_epub_reuse"}
INVALID_FOLDER_CHARS_RE = re.compile(r'[\\/:*?"<>|]')

_lib_lock = threading.Lock()


def _get_library_path():
    return get_data_file_path(LIBRARY_FILE)


def _norm_abs(path):
    return os.path.normcase(os.path.abspath(path))


def _normalize_rel(rel):
    raw = (rel or "").replace("\\", "/").strip("/")
    if not raw or raw == ".":
        return ""
    parts = [p for p in raw.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError("非法的目录路径")
    return "/".join(parts)


def _safe_resolve(save_dir, rel=""):
    if not save_dir or not os.path.isdir(save_dir):
        raise ValueError("请先选择有效的保存文件夹")
    root_abs = os.path.abspath(save_dir)
    rel_clean = _normalize_rel(rel)
    target_abs = os.path.abspath(os.path.join(root_abs, rel_clean)) if rel_clean else root_abs
    if os.path.commonpath([root_abs, target_abs]) != root_abs:
        raise ValueError("目标路径超出保存目录范围")
    return root_abs, target_abs, rel_clean


def _validate_folder_name(name):
    cleaned = (name or "").strip()
    if not cleaned:
        raise ValueError("文件夹名称不能为空")
    if cleaned in (".", "..") or cleaned.endswith(".") or INVALID_FOLDER_CHARS_RE.search(cleaned):
        raise ValueError('文件夹名称不能包含 \\ / : * ? " < > | 或以点结尾')
    if cleaned in IGNORED_DIRS:
        raise ValueError("该名称为内部保留目录名，请换一个名称")
    return cleaned


def _load_index_unlocked():
    path = _get_library_path()
    if not os.path.exists(path):
        return {"version": 1, "records": []}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("records"), list):
            return data
    except Exception as e:
        logger.warning(f"读取书库索引失败，将使用空索引：{e}")
    return {"version": 1, "records": []}


def _save_index_unlocked(data):
    path = _get_library_path()
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning(f"保存书库索引失败：{e}")


def _send_to_recycle_bin(abs_path):
    """在 Windows 上优先移入回收站，防止误删不可恢复；失败时回退到普通删除。"""
    if not os.path.exists(abs_path):
        return
    if os.name == "nt":
        try:
            class SHFILEOPSTRUCTW(ctypes.Structure):
                _fields_ = [
                    ("hwnd", wintypes.HWND),
                    ("wFunc", wintypes.UINT),
                    ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR),
                    ("fFlags", ctypes.c_uint16),
                    ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p),
                    ("lpszProgressTitle", wintypes.LPCWSTR),
                ]

            FO_DELETE = 0x0003
            FOF_SILENT = 0x0004
            FOF_NOCONFIRMATION = 0x0010
            FOF_ALLOWUNDO = 0x0040
            FOF_NOERRORUI = 0x0400

            op = SHFILEOPSTRUCTW()
            op.hwnd = None
            op.wFunc = FO_DELETE
            op.pFrom = os.path.abspath(abs_path) + "\0\0"
            op.pTo = None
            op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
            res = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
            if res == 0 and not os.path.exists(abs_path):
                return
        except Exception as e:
            logger.debug(f"移入回收站失败，回退直接删除：{e}")
    if os.path.isdir(abs_path):
        os.rmdir(abs_path)
    elif os.path.exists(abs_path):
        os.remove(abs_path)


def _count_books_recursive(dir_abs):
    total = 0
    for cur_root, dirs, files in os.walk(dir_abs):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS and not d.startswith(".")]
        stems = set()
        for fn in files:
            stem, ext = os.path.splitext(fn)
            if ext.lower() in BOOK_EXTENSIONS:
                stems.add(stem.lower())
        total += len(stems)
    return total


def _list_all_folders(root_abs):
    root_name = os.path.basename(root_abs.rstrip("\\/")) or root_abs
    result = [{"name": f"{root_name}（根目录）", "rel_dir": "", "depth": 0}]

    def _walk(cur_abs, cur_rel, depth):
        try:
            entries = sorted(os.scandir(cur_abs), key=lambda e: e.name.lower())
        except OSError:
            return
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            if entry.name in IGNORED_DIRS or entry.name.startswith("."):
                continue
            sub_rel = f"{cur_rel}/{entry.name}" if cur_rel else entry.name
            result.append({
                "name": entry.name,
                "rel_dir": sub_rel,
                "depth": depth,
            })
            _walk(entry.path, sub_rel, depth + 1)

    _walk(root_abs, "", 1)
    return result


def _build_record_lookups(records):
    by_path = {}
    by_name = {}
    name_counts = {}
    for rec in records:
        for fp in rec.get("files") or []:
            by_path[_norm_abs(fp)] = rec
            bn = os.path.basename(fp).lower()
            name_counts[bn] = name_counts.get(bn, 0) + 1
            by_name[bn] = rec
    unique_by_name = {bn: rec for bn, rec in by_name.items() if name_counts.get(bn) == 1}
    return by_path, unique_by_name


def scan_library(save_dir, rel_dir="", query="", sort_by="mtime"):
    if not save_dir or not os.path.isdir(save_dir):
        return {
            "ok": False,
            "error": "请先选择有效的保存文件夹",
            "folders": [],
            "books": [],
            "breadcrumbs": [],
            "all_folders": [],
            "rel_dir": "",
            "root_name": "",
        }

    root_abs, cur_abs, rel_clean = _safe_resolve(save_dir, rel_dir)
    if not os.path.isdir(cur_abs):
        cur_abs = root_abs
        rel_clean = ""

    root_name = os.path.basename(root_abs.rstrip("\\/")) or root_abs
    breadcrumbs = [{"name": root_name, "rel_dir": ""}]
    if rel_clean:
        acc = []
        for part in rel_clean.split("/"):
            acc.append(part)
            breadcrumbs.append({"name": part, "rel_dir": "/".join(acc)})

    with _lib_lock:
        index_data = _load_index_unlocked()
        records = index_data.get("records", [])
        by_path, unique_by_name = _build_record_lookups(records)

    q = (query or "").strip().lower()

    # 当前目录下的真实子文件夹（搜索模式下依然可展示匹配子文件夹，默认展示当前目录直接子文件夹）
    folders = []
    try:
        for entry in sorted(os.scandir(cur_abs), key=lambda e: e.name.lower()):
            if not entry.is_dir(follow_symlinks=False):
                continue
            if entry.name in IGNORED_DIRS or entry.name.startswith("."):
                continue
            if q and q not in entry.name.lower():
                continue
            sub_rel = f"{rel_clean}/{entry.name}" if rel_clean else entry.name
            try:
                st = entry.stat()
                mtime = st.st_mtime
            except OSError:
                mtime = 0.0
            folders.append({
                "name": entry.name,
                "rel_dir": sub_rel,
                "book_count": _count_books_recursive(entry.path),
                "mtime": mtime,
            })
    except OSError as e:
        return {"ok": False, "error": f"读取目录失败：{e}"}

    # 扫描书籍文件：无搜索词扫当前目录；有搜索词递归扫描当前目录及其所有子目录
    grouped = {}

    def _collect_dir(dir_abs, dir_rel):
        try:
            entries = list(os.scandir(dir_abs))
        except OSError:
            return
        for entry in entries:
            if not entry.is_file(follow_symlinks=False):
                continue
            stem, ext = os.path.splitext(entry.name)
            ext_low = ext.lower()
            if ext_low not in BOOK_EXTENSIONS:
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            key = (dir_rel, stem.lower())
            abs_p = os.path.abspath(entry.path)
            rel_p = f"{dir_rel}/{entry.name}" if dir_rel else entry.name
            rec = by_path.get(_norm_abs(abs_p)) or unique_by_name.get(entry.name.lower())

            if key not in grouped:
                grouped[key] = {
                    "id": f"{dir_rel}/{stem}" if dir_rel else stem,
                    "stem": stem,
                    "rel_dir": dir_rel,
                    "folder_label": dir_rel or "根目录",
                    "title": (rec.get("title") if rec else "") or stem,
                    "author": (rec.get("author") if rec else "") or "",
                    "source_url": (rec.get("source_url") if rec else "") or "",
                    "site_kind": (rec.get("site_kind") if rec else "") or "",
                    "chapter_count": rec.get("chapter_count") if rec else None,
                    "formats": [],
                    "rel_paths": [],
                    "total_size": 0,
                    "mtime": 0.0,
                }
            book = grouped[key]
            # 若同一本书多个文件里后扫到的那个匹配到了记录，补齐元数据
            if rec and not book["source_url"]:
                book["source_url"] = rec.get("source_url") or ""
                book["site_kind"] = rec.get("site_kind") or ""
                book["title"] = rec.get("title") or book["title"]
                book["author"] = rec.get("author") or book["author"]
                book["chapter_count"] = rec.get("chapter_count")

            book["formats"].append({
                "ext": ext_low.lstrip("."),
                "name": entry.name,
                "rel_path": rel_p,
                "size": st.st_size,
                "mtime": st.st_mtime,
            })
            book["rel_paths"].append(rel_p)
            book["total_size"] += st.st_size
            if st.st_mtime > book["mtime"]:
                book["mtime"] = st.st_mtime

    if q:
        for walk_root, dirs, _ in os.walk(cur_abs):
            dirs[:] = [d for d in dirs if d not in IGNORED_DIRS and not d.startswith(".")]
            rel_sub = os.path.relpath(walk_root, root_abs).replace("\\", "/")
            if rel_sub == ".":
                rel_sub = ""
            _collect_dir(walk_root, rel_sub)
    else:
        _collect_dir(cur_abs, rel_clean)

    books = []
    for book in grouped.values():
        book["formats"].sort(key=lambda f: (0 if f["ext"] == "txt" else 1, f["name"].lower()))
        if q:
            haystack = f"{book['stem']} {book['title']} {book['author']} {book['folder_label']}".lower()
            if q not in haystack:
                continue
        books.append(book)

    if sort_by == "name":
        books.sort(key=lambda b: (b["stem"].lower(), -b["mtime"]))
    elif sort_by == "size":
        books.sort(key=lambda b: (-b["total_size"], b["stem"].lower()))
    else:
        books.sort(key=lambda b: (-b["mtime"], b["stem"].lower()))

    return {
        "ok": True,
        "root_name": root_name,
        "rel_dir": rel_clean,
        "breadcrumbs": breadcrumbs,
        "folders": folders,
        "books": books,
        "all_folders": _list_all_folders(root_abs),
        "searching": bool(q),
    }


def create_folder(save_dir, parent_rel_dir, folder_name):
    name = _validate_folder_name(folder_name)
    _, parent_abs, parent_rel = _safe_resolve(save_dir, parent_rel_dir)
    if not os.path.isdir(parent_abs):
        raise ValueError("父目录不存在")
    new_abs = os.path.join(parent_abs, name)
    if os.path.exists(new_abs):
        raise ValueError(f"文件夹「{name}」已存在")
    os.makedirs(new_abs, exist_ok=False)
    new_rel = f"{parent_rel}/{name}" if parent_rel else name
    return {"ok": True, "rel_dir": new_rel, "name": name}


def rename_folder(save_dir, rel_dir, new_name):
    cleaned = _validate_folder_name(new_name)
    root_abs, src_abs, rel_clean = _safe_resolve(save_dir, rel_dir)
    if not rel_clean:
        raise ValueError("不能重命名根保存目录")
    if not os.path.isdir(src_abs):
        raise ValueError("目标文件夹不存在")

    parent_abs = os.path.dirname(src_abs)
    dst_abs = os.path.join(parent_abs, cleaned)
    if _norm_abs(src_abs) == _norm_abs(dst_abs):
        return {"ok": True, "rel_dir": rel_clean}
    if os.path.exists(dst_abs):
        raise ValueError(f"文件夹「{cleaned}」已存在")

    os.rename(src_abs, dst_abs)

    # 同步更新书库索引中的文件路径前缀
    src_prefix = _norm_abs(src_abs) + os.sep
    with _lib_lock:
        index_data = _load_index_unlocked()
        changed = False
        for rec in index_data.get("records", []):
            new_files = []
            for fp in rec.get("files") or []:
                nf = _norm_abs(fp)
                if nf.startswith(src_prefix):
                    suffix = os.path.abspath(fp)[len(os.path.abspath(src_abs)):]
                    new_files.append(os.path.abspath(dst_abs) + suffix)
                    changed = True
                else:
                    new_files.append(fp)
            rec["files"] = new_files
        if changed:
            _save_index_unlocked(index_data)

    new_rel = os.path.relpath(dst_abs, root_abs).replace("\\", "/")
    return {"ok": True, "rel_dir": new_rel}


def delete_folder(save_dir, rel_dir):
    _, target_abs, rel_clean = _safe_resolve(save_dir, rel_dir)
    if not rel_clean:
        raise ValueError("不能删除根保存目录")
    if not os.path.isdir(target_abs):
        raise ValueError("文件夹不存在")
    if any(os.scandir(target_abs)):
        raise ValueError("文件夹内还有文件或子文件夹，请先移走或删除后再删除该文件夹")
    _send_to_recycle_bin(target_abs)
    return {"ok": True}


def move_books(save_dir, rel_paths, target_rel_dir):
    if not rel_paths:
        return {"ok": True, "moved": 0}
    _, target_abs, _ = _safe_resolve(save_dir, target_rel_dir)
    if not os.path.isdir(target_abs):
        raise ValueError("目标文件夹不存在")

    moved_map = {}
    moved_count = 0
    skipped = 0
    errors = []

    for rel_p in rel_paths:
        try:
            _, src_abs, _ = _safe_resolve(save_dir, rel_p)
            if not os.path.isfile(src_abs):
                continue
            dst_abs = os.path.join(target_abs, os.path.basename(src_abs))
            if _norm_abs(src_abs) == _norm_abs(dst_abs):
                skipped += 1
                continue
            if os.path.exists(dst_abs):
                errors.append(f"目标目录已存在同名文件：{os.path.basename(src_abs)}")
                continue
            shutil.move(src_abs, dst_abs)
            moved_map[_norm_abs(src_abs)] = os.path.abspath(dst_abs)
            moved_count += 1
        except Exception as e:
            errors.append(str(e))

    if moved_map:
        with _lib_lock:
            index_data = _load_index_unlocked()
            changed = False
            for rec in index_data.get("records", []):
                new_files = []
                for fp in rec.get("files") or []:
                    nf = _norm_abs(fp)
                    if nf in moved_map:
                        new_files.append(moved_map[nf])
                        changed = True
                    else:
                        new_files.append(fp)
                rec["files"] = new_files
            if changed:
                _save_index_unlocked(index_data)

    if errors and moved_count == 0:
        raise ValueError("\n".join(errors[:3]))
    return {"ok": True, "moved": moved_count, "skipped": skipped, "warnings": errors}


def delete_books(save_dir, rel_paths):
    if not rel_paths:
        return {"ok": True, "deleted": 0}
    deleted_norms = set()
    deleted_count = 0
    for rel_p in rel_paths:
        _, src_abs, _ = _safe_resolve(save_dir, rel_p)
        if os.path.isfile(src_abs):
            _send_to_recycle_bin(src_abs)
            deleted_norms.add(_norm_abs(src_abs))
            deleted_count += 1

    if deleted_norms:
        with _lib_lock:
            index_data = _load_index_unlocked()
            kept_records = []
            for rec in index_data.get("records", []):
                rem = [fp for fp in (rec.get("files") or []) if _norm_abs(fp) not in deleted_norms]
                if rem:
                    rec["files"] = rem
                    kept_records.append(rec)
            index_data["records"] = kept_records
            _save_index_unlocked(index_data)

    return {"ok": True, "deleted": deleted_count}


def open_book_file(save_dir, rel_path):
    _, abs_p, _ = _safe_resolve(save_dir, rel_path)
    if not os.path.isfile(abs_p):
        raise ValueError("文件不存在，可能已被移动或删除")
    if os.name == "nt":
        os.startfile(abs_p)
    else:
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.Popen([opener, abs_p])
    return {"ok": True}


def reveal_in_explorer(save_dir, rel_path):
    _, abs_p, _ = _safe_resolve(save_dir, rel_path)
    if not os.path.exists(abs_p):
        raise ValueError("目标文件或文件夹不存在")
    if os.name == "nt":
        subprocess.Popen(["explorer", f"/select,{abs_p}"])
    else:
        parent = abs_p if os.path.isdir(abs_p) else os.path.dirname(abs_p)
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.Popen([opener, parent])
    return {"ok": True}


def get_recorded_book_state(target_dir, source_url, old_abs_paths=None):
    """查询某本书上次记录的远端指纹、增量同步状态（chapter_keys / last_max_page）及本地文件路径。"""
    empty = {"remote_signature": "", "sync_state": None, "files": []}
    if not source_url or not target_dir:
        return empty
    target_dir_norm = _norm_abs(target_dir)
    old_norms = {_norm_abs(p) for p in (old_abs_paths or []) if p}
    with _lib_lock:
        index_data = _load_index_unlocked()
        for rec in index_data.get("records", []):
            if rec.get("source_url") != source_url:
                continue
            rec_files = [os.path.abspath(fp) for fp in (rec.get("files") or []) if fp and os.path.isfile(fp)]
            matched = False
            if old_norms and any(_norm_abs(fp) in old_norms for fp in rec_files):
                matched = True
            elif any(_norm_abs(os.path.dirname(fp)) == target_dir_norm for fp in rec_files):
                matched = True
            if matched:
                same_dir_files = [fp for fp in rec_files if _norm_abs(os.path.dirname(fp)) == target_dir_norm]
                return {
                    "remote_signature": (rec.get("remote_signature") or "").strip(),
                    "sync_state": rec.get("sync_state") if isinstance(rec.get("sync_state"), dict) else None,
                    "files": same_dir_files or [os.path.abspath(p) for p in (old_abs_paths or []) if p and os.path.isfile(p)],
                }
    return empty


def get_recorded_signature(target_dir, source_url, old_abs_paths=None):
    """查询某本书在当前目录下上次记录的远端内容指纹，用于点击「更新」时先判断是否需要重下。"""
    return get_recorded_book_state(target_dir, source_url, old_abs_paths=old_abs_paths).get("remote_signature", "")


def load_local_book_chapters(old_files, expected_count, temp_reuse_dir, need_epub_assets=False):
    """从已有本地 TXT / EPUB 还原旧章节列表（与旧 EPUB 封面、旧章插图），用于零网络增量复用。

    返回 (chapters_list | None, cover_path | None)。若本地章节数与 expected_count 不一致返回 (None, None)。
    """
    if not old_files or not expected_count or int(expected_count) <= 0:
        return None, None

    txt_path = next((p for p in old_files if p.lower().endswith(".txt") and os.path.isfile(p)), None)
    epub_path = next((p for p in old_files if p.lower().endswith(".epub") and os.path.isfile(p)), None)

    txt_chapters = parse_chapters_from_txt(txt_path, expected_count=expected_count) if txt_path else None
    epub_assets = None
    if epub_path and (need_epub_assets or txt_chapters is None):
        epub_assets = extract_existing_epub_assets(epub_path, temp_reuse_dir, expected_count=expected_count)

    cover_path = epub_assets.get("cover_path") if epub_assets else None
    epub_chapters = epub_assets.get("chapters") if epub_assets else None

    if txt_chapters is not None:
        if epub_chapters is not None and len(epub_chapters) == len(txt_chapters):
            for idx, ch in enumerate(txt_chapters):
                ch["images"] = list(epub_chapters[idx].get("images") or [])
        return txt_chapters, cover_path

    if epub_chapters is not None:
        return epub_chapters, cover_path

    return None, None


def record_download(
    target_dir,
    source_url,
    site_kind,
    title,
    author,
    saved_paths,
    chapter_count=None,
    replace_old_paths=None,
    remote_signature="",
    sync_state=None,
):
    """记录本次下载元数据；若是追更/重下且作者改了标题，自动用新文件名替换旧文件。"""
    clean_saved = [os.path.abspath(p) for p in (saved_paths or []) if p and os.path.isfile(p)]
    if not clean_saved:
        return {"replaced": []}

    saved_norms = {_norm_abs(p) for p in clean_saved}
    target_dir_norm = _norm_abs(target_dir)
    replaced = []

    with _lib_lock:
        index_data = _load_index_unlocked()
        records = index_data.get("records", [])

        # 收集需要被新名字替换掉的旧文件（显式传入的旧路径 + 同目录同源链接的历史旧文件）
        old_candidates = set()
        for op in (replace_old_paths or []):
            if op:
                old_candidates.add(os.path.abspath(op))

        matched_rec = None
        for rec in records:
            if source_url and rec.get("source_url") == source_url:
                rec_files = [os.path.abspath(fp) for fp in (rec.get("files") or [])]
                if any(_norm_abs(os.path.dirname(fp)) == target_dir_norm for fp in rec_files):
                    matched_rec = rec
                    for fp in rec_files:
                        if _norm_abs(os.path.dirname(fp)) == target_dir_norm:
                            old_candidates.add(fp)
                    break

        # 若旧文件名与本次新保存的文件名不同，移入回收站完成「替换成新名字」
        for old_p in old_candidates:
            if _norm_abs(old_p) not in saved_norms and os.path.isfile(old_p):
                try:
                    _send_to_recycle_bin(old_p)
                    replaced.append(old_p)
                    logger.info(f"已用新标题替换旧文件：{old_p}")
                except Exception as e:
                    logger.warning(f"清理旧文件失败：{old_p} ({e})")

        now_ts = time.time()
        if matched_rec is not None:
            # 保留该记录在其他目录下（如有）且仍存在的文件 + 本次新保存的文件
            other_dir_files = [
                os.path.abspath(fp)
                for fp in (matched_rec.get("files") or [])
                if _norm_abs(os.path.dirname(fp)) != target_dir_norm and os.path.isfile(fp)
            ]
            matched_rec["title"] = title or matched_rec.get("title") or ""
            matched_rec["author"] = author or matched_rec.get("author") or ""
            matched_rec["site_kind"] = site_kind or matched_rec.get("site_kind") or ""
            if chapter_count is not None:
                matched_rec["chapter_count"] = chapter_count
            if remote_signature:
                matched_rec["remote_signature"] = remote_signature
            elif remote_signature == "":
                matched_rec["remote_signature"] = ""
            if isinstance(sync_state, dict):
                matched_rec["sync_state"] = sync_state
            matched_rec["downloaded_at"] = now_ts
            matched_rec["files"] = other_dir_files + clean_saved
        else:
            # 清理其他记录中对本次新路径的重复引用
            for rec in records:
                rec["files"] = [fp for fp in (rec.get("files") or []) if _norm_abs(fp) not in saved_norms]
            records = [r for r in records if r.get("files")]
            new_rec = {
                "source_url": source_url or "",
                "site_kind": site_kind or "",
                "title": title or "",
                "author": author or "",
                "chapter_count": chapter_count,
                "remote_signature": remote_signature or "",
                "downloaded_at": now_ts,
                "files": clean_saved,
            }
            if isinstance(sync_state, dict):
                new_rec["sync_state"] = sync_state
            records.append(new_rec)

        index_data["records"] = records
        _save_index_unlocked(index_data)

    return {"replaced": replaced}
