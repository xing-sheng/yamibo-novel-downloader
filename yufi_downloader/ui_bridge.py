import json
import logging
import threading
import uuid

logger = logging.getLogger(__name__)

_web_window = None
_pending_confirms = {}
_confirm_lock = threading.Lock()


def bind_web_window(window):
    global _web_window
    _web_window = window


def emit_event(event_type, payload=None):
    """线程安全地向前端 WebView 推送事件。"""
    win = _web_window
    if win is None:
        return
    data = {"type": event_type, **(payload or {})}
    js = f"window.__onBackendEvent && window.__onBackendEvent({json.dumps(data, ensure_ascii=False)})"
    try:
        win.evaluate_js(js)
    except Exception as e:
        logger.debug(f"emit_event({event_type}) skipped: {e}")


def update_status(text, color="green"):
    clean_text = " ".join(str(text).split())
    emit_event("status", {"text": clean_text, "color": color})


def update_progress(value, text):
    try:
        pct = max(0.0, min(1.0, float(value)))
    except Exception:
        pct = 0.0
    emit_event("driver_progress", {"value": pct, "text": str(text)})


def show_error(title, message):
    emit_event("dialog", {"level": "error", "title": str(title), "message": str(message)})


def show_info(title, message):
    emit_event("dialog", {"level": "info", "title": str(title), "message": str(message)})


def notify_driver_version(browser_type, version):
    emit_event("driver_version", {"browser": browser_type, "version": version})


def notify_driver_updating(active):
    emit_event("driver_updating", {"active": bool(active)})


def notify_task_state(running):
    emit_event("task_state", {"running": bool(running)})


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
