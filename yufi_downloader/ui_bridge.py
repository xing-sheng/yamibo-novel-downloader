import datetime
import json
import logging
import queue
import threading
import uuid

logger = logging.getLogger(__name__)

_web_window = None
_pending_confirms = {}
_confirm_lock = threading.Lock()
_state_lock = threading.Lock()
_log_history = []
_last_status = {"text": "等待开始", "color": "green"}
_task_running = False
_event_queue = queue.Queue()
_event_worker_started = False
_event_worker_lock = threading.Lock()


def _ensure_event_worker():
    global _event_worker_started
    if _event_worker_started:
        return
    with _event_worker_lock:
        if _event_worker_started:
            return
        _event_worker_started = True

        def _loop():
            while True:
                win, event_type, js = _event_queue.get()
                try:
                    if win is not None:
                        win.evaluate_js(js)
                except Exception as e:
                    logger.debug(f"emit_event({event_type}) skipped: {e}")
                finally:
                    _event_queue.task_done()

        threading.Thread(target=_loop, name="ui-event-dispatcher", daemon=True).start()


def bind_web_window(window):
    global _web_window
    _web_window = window
    _ensure_event_worker()


def emit_event(event_type, payload=None):
    """线程安全、非阻塞地向前端 WebView 推送事件（严禁在 WinForms UI 线程同步调用 evaluate_js 导致死锁）。"""
    win = _web_window
    if win is None:
        return
    _ensure_event_worker()
    data = {"type": event_type, **(payload or {})}
    js = f"window.__onBackendEvent && window.__onBackendEvent({json.dumps(data, ensure_ascii=False)})"
    _event_queue.put((win, event_type, js))


def update_status(text, color="green"):
    clean_text = " ".join(str(text).split())
    with _state_lock:
        _last_status["text"] = clean_text
        _last_status["color"] = color
    emit_event("status", {"text": clean_text, "color": color})


def push_log(text, level="info"):
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    first_line = str(text or "").strip().splitlines()[0] if str(text or "").strip() else ""
    if not first_line:
        return
    entry = {"time": ts, "level": level, "text": first_line}
    with _state_lock:
        _log_history.append(entry)
        if len(_log_history) > 300:
            del _log_history[:-300]
    emit_event("log", entry)


def clear_log_history():
    with _state_lock:
        _log_history.clear()


def get_ui_snapshot():
    with _state_lock:
        return {
            "status": dict(_last_status),
            "task_running": _task_running,
            "logs": list(_log_history),
        }


class WebViewLogHandler(logging.Handler):
    """将 yufi_downloader 日志实时同步到前端可折叠日志抽屉。"""

    def emit(self, record):
        try:
            msg = self.format(record)
            if record.levelno >= logging.ERROR:
                level = "error"
            elif record.levelno >= logging.WARNING:
                level = "warn"
            else:
                level = "info"
            push_log(msg, level=level)
        except Exception:
            pass


def show_error(title, message):
    emit_event("dialog", {"level": "error", "title": str(title), "message": str(message)})


def show_info(title, message):
    emit_event("dialog", {"level": "info", "title": str(title), "message": str(message)})


def notify_login_state(logged_in, username=""):
    emit_event("login_state", {"logged_in": bool(logged_in), "username": username or ""})


def notify_task_state(running):
    global _task_running
    with _state_lock:
        _task_running = bool(running)
    emit_event("task_state", {"running": bool(running)})


def notify_browser_state(is_open, url=""):
    emit_event("browser_state", {"open": bool(is_open), "url": url or ""})


def notify_browser_url(url, kind="", downloadable=False):
    emit_event("browser_url", {"url": url or "", "kind": kind or "", "downloadable": bool(downloadable)})


def notify_library_updated():
    emit_event("library_updated", {})


def ask_user_confirm(title, message):
    """阻塞当前工作线程，直到用户在前端弹窗中点击确认或取消。"""
    if _web_window is None:
        return False
    req_id = uuid.uuid4().hex
    event = threading.Event()
    holder = {"event": event, "result": False}
    with _confirm_lock:
        _pending_confirms[req_id] = holder

    emit_event("confirm", {"id": req_id, "title": str(title), "message": str(message)})
    event.wait()
    with _confirm_lock:
        _pending_confirms.pop(req_id, None)
    return bool(holder["result"])


def resolve_confirm(req_id, ok):
    with _confirm_lock:
        holder = _pending_confirms.get(req_id)
    if holder is not None:
        holder["result"] = bool(ok)
        holder["event"].set()
