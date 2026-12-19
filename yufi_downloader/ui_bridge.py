import threading
import tkinter.messagebox as tk_messagebox

root = None
label_status = None
progress_window = None
progress_bar = None
progress_label = None


def bind_main_window(main_root, status_label=None):
    global root, label_status
    root = main_root
    if status_label is not None:
        label_status = status_label


def bind_status_label(status_label):
    global label_status
    label_status = status_label


def bind_progress_widgets(window=None, bar=None, label=None):
    global progress_window, progress_bar, progress_label
    progress_window = window
    progress_bar = bar
    progress_label = label


def update_status(text, color="green"):
    clean_text = " ".join(str(text).split())
    if len(clean_text) > 45:
        clean_text = clean_text[:45] + "..."

    def _update():
        if label_status is not None:
            label_status.configure(text=f"下载状态: {clean_text}", text_color=color)
        if root is not None:
            root.update_idletasks()
    if root is not None:
        root.after(0, _update)


def update_progress(value, text):
    def _update():
        if progress_bar is not None:
            progress_bar.set(value)
        if progress_label is not None:
            progress_label.configure(text=text)
        if progress_window is not None:
            progress_window.update_idletasks()
    if root is not None:
        root.after(0, _update)


def show_error(title, message):
    """线程安全地弹出错误对话框。"""
    if root is not None:
        root.after(0, lambda: tk_messagebox.showerror(title, message))
    else:
        tk_messagebox.showerror(title, message)


def ask_user_confirm(title, message):
    result = [False]
    event = threading.Event()

    def _ask():
        try:
            result[0] = tk_messagebox.askokcancel(title, message)
        finally:
            event.set()

    if root is not None:
        root.after(0, _ask)
        event.wait()
    return result[0]
