import logging
import mimetypes
import os
import re
import threading
import time
from urllib.parse import quote, urlparse

logger = logging.getLogger(__name__)

NEW_SITE_HOME_URL = "https://www.yamibo.com/site/novel"
FORUM_HOME_URL = "https://bbs.yamibo.com/forum-49-1.html"
DEFAULT_BROWSE_URL = NEW_SITE_HOME_URL

TAB_DEFAULTS = {
    "forum": FORUM_HOME_URL,
    "new_site": NEW_SITE_HOME_URL,
}

# 注入到内置浏览标签页的滚动位置记忆脚本：
# 解决新站（Cache-Control: no-store 禁用 BFCache）点进小说后按回退键回到页面顶部的问题。
_SCROLL_RESTORE_JS = r"""
(function () {
  if (window.__yufiScrollRestoreInstalled) return;
  window.__yufiScrollRestoreInstalled = true;

  var KEY_PREFIX = "__yufi_scroll_v2:";
  var isRestoring = false;
  var userMoved = false;

  function markMoved() { userMoved = true; }
  window.addEventListener("wheel", markMoved, { passive: true });
  window.addEventListener("touchmove", markMoved, { passive: true });
  window.addEventListener("keydown", markMoved, { passive: true });
  window.addEventListener("mousedown", markMoved, { passive: true });

  function curKey() {
    return KEY_PREFIX + location.href;
  }
  function getScrollY() {
    var se = document.scrollingElement || document.documentElement;
    return Math.round(window.scrollY || window.pageYOffset || (se && se.scrollTop) || (document.body && document.body.scrollTop) || 0);
  }
  function saveScroll(force) {
    if (isRestoring && !force) return;
    try {
      var y = getScrollY();
      if (y > 0 || userMoved) {
        sessionStorage.setItem(curKey(), String(y));
      }
    } catch (e) {}
  }

  var saveTimer = null;
  window.addEventListener("scroll", function () {
    if (isRestoring) return;
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(function () { saveScroll(false); }, 80);
  }, { passive: true });

  document.addEventListener("click", function (ev) {
    var el = ev.target && ev.target.closest ? ev.target.closest("a") : null;
    if (el && el.href) saveScroll(true);
  }, true);

  window.addEventListener("pagehide", function () { saveScroll(false); });
  window.addEventListener("beforeunload", function () { saveScroll(false); });

  function isBackForward() {
    try {
      var entries = performance.getEntriesByType && performance.getEntriesByType("navigation");
      if (entries && entries.length > 0 && entries[0].type === "back_forward") return true;
      if (performance.navigation && performance.navigation.type === 2) return true;
    } catch (e) {}
    return false;
  }

  function restoreScrollNow(explicitY) {
    var targetY = typeof explicitY === "number" ? explicitY : 0;
    if (!targetY) {
      try {
        targetY = parseInt(sessionStorage.getItem(curKey()) || "0", 10) || 0;
      } catch (e) {
        targetY = 0;
      }
    }
    if (!targetY || targetY <= 0) return false;

    isRestoring = true;
    try {
      if ("scrollRestoration" in history) history.scrollRestoration = "manual";
    } catch (e) {}

    var cancelled = false;
    var finish = function () {
      cancelled = true;
      isRestoring = false;
    };
    window.addEventListener("wheel", finish, { passive: true, once: true });
    window.addEventListener("touchstart", finish, { passive: true, once: true });
    window.addEventListener("mousedown", finish, { passive: true, once: true });
    window.addEventListener("keydown", finish, { passive: true, once: true });

    var apply = function () {
      if (cancelled) return;
      var se = document.scrollingElement || document.documentElement;
      window.scrollTo(0, targetY);
      if (se) se.scrollTop = targetY;
      if (document.body) document.body.scrollTop = targetY;
    };

    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", apply, { once: true });
    } else {
      apply();
    }
    window.addEventListener("load", apply, { once: true });
    [0, 40, 120, 260, 480, 800].forEach(function (ms) {
      setTimeout(apply, ms);
    });
    setTimeout(function () {
      isRestoring = false;
    }, 900);
    return true;
  }

  window.__yufiSaveScroll = saveScroll;
  window.__yufiRestoreScroll = restoreScrollNow;

  if (isBackForward()) {
    restoreScrollNow();
  }
})();
"""


def classify_site_tab(url):
    try:
        host = (urlparse(url or "").netloc or "").lower()
    except Exception:
        return None
    if "bbs.yamibo.com" in host:
        return "forum"
    if "yamibo.com" in host:
        return "new_site"
    return None


class EmbeddedBrowserPanel:
    """在 pywebview 主 WinForms 窗口上半区挂载「论坛 / 新站」双标签懒加载 Edge WebView2。

    - 收起状态：主 UI WebView 占满全屏（完整展示二次元背景图与底部控制坞）。
    - 展开状态：上方按需懒加载「论坛」与「新站」两个独立 WebView2 标签页（共享同一 Cookie 环境），
      切换站点时仅切换显隐，零刷新、完整保留滚动位置与各自独立的前进/后退历史；下方固定保留下载器控制栏。
    """

    def __init__(
        self,
        pywebview_window,
        on_url_change=None,
        on_cookies_ready=None,
        on_new_site_cookies_ready=None,
        on_state_change=None,
    ):
        self._window = pywebview_window
        self._on_url_change = on_url_change
        self._on_cookies_ready = on_cookies_ready
        self._on_new_site_cookies_ready = on_new_site_cookies_ready
        self._on_state_change = on_state_change

        self._lock = threading.Lock()
        self._splitter = None
        self._tabs = {
            "forum": {"wv": None, "ready": False, "pending_url": None, "url": "", "want_scroll_restore": False},
            "new_site": {"wv": None, "ready": False, "pending_url": None, "url": "", "want_scroll_restore": False},
        }
        self._active_tab = "new_site"
        self._is_open = False
        self._suspended = False
        self._pending_nav_timer = None
        self._bg_filter_installed = False
        self._bg_mapped_path = ""
        self._dock_phys_h = 285
        self._saved_form_size = None
        self._expanded_for_browser = False

    @property
    def is_open(self):
        return self._is_open

    @property
    def active_tab(self):
        return self._active_tab

    @property
    def current_url(self):
        tab = self._tabs.get(self._active_tab)
        if not tab:
            return ""
        return tab["url"] or tab["pending_url"] or ""

    def _get_form_and_ui_wv(self):
        if os.name != "nt" or self._window is None:
            return None, None
        form = getattr(self._window, "native", None)
        if form is None or getattr(form, "browser", None) is None:
            return None, None
        return form, form.browser.webview

    def _run_on_ui(self, fn):
        form, _ = self._get_form_and_ui_wv()
        if form is None or form.IsDisposed:
            return
        import System
        if form.InvokeRequired:
            form.Invoke(System.Action(fn))
        else:
            fn()

    def _get_dpi_scale(self, form):
        try:
            import ctypes
            hwnd = int(form.Handle.ToInt64())
            dpi = ctypes.windll.user32.GetDpiForWindow(hwnd)
            if dpi and dpi >= 96:
                return max(1.0, float(dpi) / 96.0)
        except Exception:
            pass
        try:
            dpi = getattr(form, "DeviceDpi", 96) or 96
            return max(1.0, float(dpi) / 96.0)
        except Exception:
            return 1.0

    def _begin_atomic_layout(self, form, ui_wv):
        import System.Drawing as Drawing
        try:
            dark = Drawing.Color.FromArgb(255, 20, 24, 36)
            form.BackColor = dark
            if ui_wv is not None:
                ui_wv.DefaultBackgroundColor = dark
        except Exception:
            pass
        try:
            import ctypes
            hwnd = int(form.Handle.ToInt64())
            ctypes.windll.user32.SendMessageW(hwnd, 0x000B, 0, 0)  # WM_SETREDRAW = False
        except Exception:
            pass
        try:
            form.SuspendLayout()
        except Exception:
            pass

    def _end_atomic_layout(self, form):
        try:
            form.ResumeLayout(True)
        except Exception:
            pass
        try:
            import ctypes
            hwnd = int(form.Handle.ToInt64())
            ctypes.windll.user32.SendMessageW(hwnd, 0x000B, 1, 0)  # WM_SETREDRAW = True
            # RDW_INVALIDATE(0x1) | RDW_ERASE(0x4) | RDW_ALLCHILDREN(0x80) | RDW_UPDATENOW(0x100) | RDW_FRAME(0x400)
            ctypes.windll.user32.RedrawWindow(hwnd, None, None, 0x0585)
        except Exception:
            pass

    def _compute_dock_pixels(self, form):
        max_allowed = max(180, int(form.ClientSize.Height * 0.65))
        return max(36, min(int(self._dock_phys_h), max_allowed))

    def _ensure_splitter(self, form):
        if self._splitter is not None:
            return self._splitter
        import System.Drawing as Drawing
        import System.Windows.Forms as WinForms

        splitter = WinForms.Splitter()
        splitter.Dock = WinForms.DockStyle.Bottom
        splitter.Height = 5
        splitter.BackColor = Drawing.Color.FromArgb(255, 42, 52, 78)
        form.Controls.Add(splitter)
        self._splitter = splitter
        return splitter

    def _ensure_tab_webview(self, form, ui_wv, tab_key, initial_url):
        tab = self._tabs[tab_key]
        if tab["wv"] is not None:
            return tab

        import System.Drawing as Drawing
        import System.Windows.Forms as WinForms
        from Microsoft.Web.WebView2.WinForms import WebView2

        bwv = WebView2()
        bwv.Dock = WinForms.DockStyle.Fill
        bwv.DefaultBackgroundColor = Drawing.Color.FromArgb(255, 20, 24, 36)
        bwv.Visible = False
        form.Controls.Add(bwv)

        tab["wv"] = bwv
        tab["ready"] = False
        tab["pending_url"] = initial_url

        def _on_ready(sender, args, _tab_key=tab_key, _tab=tab, _bwv=bwv):
            if not args.IsSuccess:
                logger.error(f"内置浏览标签 [{_tab_key}] 初始化失败：{args.InitializationException}")
                return
            _tab["ready"] = True
            core = _bwv.CoreWebView2
            try:
                core.Settings.IsGeneralAutofillEnabled = True
                core.Settings.IsPasswordAutosaveEnabled = True
            except Exception as e:
                logger.debug(f"启用 WebView2 密码自动填充失败：{e}")

            try:
                core.AddScriptToExecuteOnDocumentCreatedAsync(_SCROLL_RESTORE_JS)
            except Exception as e:
                logger.debug(f"注入回退滚动位置记忆脚本失败：{e}")

            def _on_new_window(s, e):
                try:
                    e.Handled = True
                    if e.Uri:
                        try:
                            s.ExecuteScriptAsync("window.__yufiSaveScroll && window.__yufiSaveScroll(true);")
                        except Exception:
                            pass
                        s.Navigate(e.Uri)
                except Exception:
                    pass

            def _on_source_changed(s, e):
                try:
                    new_url = str(s.Source or "")
                    _tab["url"] = new_url
                    if self._active_tab == _tab_key and self._on_url_change:
                        threading.Thread(target=self._on_url_change, args=(new_url,), daemon=True).start()
                except Exception:
                    pass

            def _on_nav_completed(s, e):
                try:
                    cur = str(s.Source or "")
                    _tab["url"] = cur
                    want_restore = bool(_tab.get("want_scroll_restore"))
                    _tab["want_scroll_restore"] = False
                    try:
                        if want_restore:
                            s.ExecuteScriptAsync(_SCROLL_RESTORE_JS + "\nwindow.__yufiRestoreScroll && window.__yufiRestoreScroll();")
                        else:
                            s.ExecuteScriptAsync(_SCROLL_RESTORE_JS)
                    except Exception:
                        pass
                    if self._active_tab == _tab_key and self._on_url_change:
                        threading.Thread(target=self._on_url_change, args=(cur,), daemon=True).start()
                    if "yamibo.com" in cur:
                        self._extract_cookies_async(_bwv)
                except Exception:
                    pass

            core.NewWindowRequested += _on_new_window
            core.SourceChanged += _on_source_changed
            core.NavigationCompleted += _on_nav_completed
            try:
                def _on_frame_nav_completed(s, e):
                    try:
                        if "action=login" in (_tab.get("url") or "").lower():
                            self._extract_cookies_async(_bwv)
                    except Exception:
                        pass
                core.FrameNavigationCompleted += _on_frame_nav_completed
            except Exception:
                pass

            nav_to = _tab["pending_url"] or TAB_DEFAULTS[_tab_key]
            _tab["pending_url"] = None
            core.Navigate(nav_to)

        bwv.CoreWebView2InitializationCompleted += _on_ready
        env = ui_wv.CoreWebView2.Environment if ui_wv.CoreWebView2 is not None else None
        bwv.EnsureCoreWebView2Async(env)
        return tab

    def _expand_window_if_needed(self, form):
        import System.Drawing as Drawing
        import System.Windows.Forms as WinForms

        if self._is_open:
            return
        if form.WindowState == WinForms.FormWindowState.Normal:
            scale = self._get_dpi_scale(form)
            self._saved_form_size = (form.Width, form.Height)
            min_browse_w = int(round(920 * scale))
            min_browse_h = int(round(720 * scale))
            new_w = max(form.Width, min_browse_w)
            new_h = max(form.Height, min_browse_h)
            if new_w != form.Width or new_h != form.Height:
                form.Size = Drawing.Size(new_w, new_h)
                self._expanded_for_browser = True
            else:
                self._expanded_for_browser = False
        else:
            self._expanded_for_browser = False

    def switch_tab(self, tab_key, url=None, dock_phys_h=None, force_reload=False):
        if tab_key not in self._tabs:
            tab_key = self._active_tab
        explicit_url = (url or "").strip()
        if dock_phys_h is not None:
            try:
                val = int(dock_phys_h)
                if val >= 36:
                    self._dock_phys_h = max(36, min(720, val))
            except (TypeError, ValueError):
                pass

        def _ui_switch():
            import System.Windows.Forms as WinForms

            form, ui_wv = self._get_form_and_ui_wv()
            if form is None or ui_wv is None:
                return

            self._begin_atomic_layout(form, ui_wv)
            try:
                self._expand_window_if_needed(form)
                splitter = self._ensure_splitter(form)

                self._suspended = False
                self._active_tab = tab_key
                tab = self._tabs[tab_key]
                initial_url = explicit_url or tab["url"] or tab["pending_url"] or TAB_DEFAULTS[tab_key]
                was_new = tab["wv"] is None
                self._ensure_tab_webview(form, ui_wv, tab_key, initial_url)

                # 仅显示当前标签页，隐藏另一标签页（保留完整 DOM 与滚动位置）
                for key, t in self._tabs.items():
                    if t["wv"] is not None:
                        t["wv"].Visible = (key == tab_key)

                ui_wv.Dock = WinForms.DockStyle.Bottom
                ui_wv.Height = self._compute_dock_pixels(form)
                splitter.Visible = True
                ui_wv.SendToBack()
                splitter.BringToFront()
                tab["wv"].BringToFront()

                self._is_open = True
            finally:
                self._end_atomic_layout(form)

            if not was_new and explicit_url:
                if tab["ready"] and tab["wv"].CoreWebView2 is not None:
                    if force_reload or explicit_url != tab["url"]:
                        tab["wv"].CoreWebView2.Navigate(explicit_url)
                else:
                    tab["pending_url"] = explicit_url

            active_url = explicit_url or tab["url"] or tab["pending_url"] or TAB_DEFAULTS[tab_key]
            if self._on_state_change:
                threading.Thread(target=self._on_state_change, args=(True, active_url), daemon=True).start()
            if self._on_url_change and active_url:
                threading.Thread(target=self._on_url_change, args=(active_url,), daemon=True).start()

        self._run_on_ui(_ui_switch)

    def open(self, url=None, dock_phys_h=None, force_reload=False):
        explicit_url = (url or "").strip()
        if explicit_url:
            target_tab = classify_site_tab(explicit_url) or self._active_tab
            self.switch_tab(target_tab, url=explicit_url, dock_phys_h=dock_phys_h, force_reload=force_reload)
        else:
            self.switch_tab(self._active_tab, url=None, dock_phys_h=dock_phys_h, force_reload=force_reload)

    def clear_forum_cookies_and_open(self, url):
        """先彻底清除论坛 Cookie，等待清理落盘后再导航打开登录页。

        避免 DeleteAllCookies() 异步竞争把新登录页下发的 saltkey 清掉，导致 Discuz formhash 校验失败（点登录无反应）。
        """
        def _ui_clear_and_open():
            import System.Windows.Forms as WinForms
            from System import Action
            from System.Collections.Generic import List
            from System.Threading.Tasks import Task, TaskScheduler
            from Microsoft.Web.WebView2.Core import CoreWebView2Cookie

            form, ui_wv = self._get_form_and_ui_wv()
            if form is None or ui_wv is None:
                return

            # 挑选任意已就绪的 CoreWebView2（全部共享同一个 CookieManager）
            cm = None
            for t in self._tabs.values():
                if t["wv"] is not None and t["wv"].CoreWebView2 is not None:
                    cm = t["wv"].CoreWebView2.CookieManager
                    break
            if cm is None and ui_wv.CoreWebView2 is not None:
                cm = ui_wv.CoreWebView2.CookieManager

            def _finish_open():
                self.open(url, force_reload=True)

            if cm is None:
                _finish_open()
                return

            def _schedule_open_after_flush():
                if self._pending_nav_timer is not None:
                    try:
                        self._pending_nav_timer.Stop()
                        self._pending_nav_timer.Dispose()
                    except Exception:
                        pass
                    self._pending_nav_timer = None

                timer = WinForms.Timer()
                timer.Interval = 220

                def _on_tick(s, e):
                    try:
                        timer.Stop()
                        timer.Dispose()
                    except Exception:
                        pass
                    if self._pending_nav_timer is timer:
                        self._pending_nav_timer = None
                    _finish_open()

                timer.Tick += _on_tick
                self._pending_nav_timer = timer
                timer.Start()

            try:
                scheduler = TaskScheduler.FromCurrentSynchronizationContext()

                def _on_got(task):
                    try:
                        for c in task.Result:
                            cm.DeleteCookie(c)
                    except Exception as e:
                        logger.debug(f"按域清理论坛 Cookie 失败，回退 DeleteAllCookies：{e}")
                        try:
                            cm.DeleteAllCookies()
                        except Exception:
                            pass
                    _schedule_open_after_flush()

                cm.GetCookiesAsync("https://bbs.yamibo.com").ContinueWith(
                    Action[Task[List[CoreWebView2Cookie]]](_on_got),
                    scheduler,
                )
            except Exception as e:
                logger.debug(f"清理论坛 Cookie 异常：{e}")
                try:
                    cm.DeleteAllCookies()
                except Exception:
                    pass
                _schedule_open_after_flush()

        self._run_on_ui(_ui_clear_and_open)

    def clear_forum_cookies(self, reload_forum=False):
        """仅清除 bbs.yamibo.com 的 Cookie（不影响新站与已保存密码）。"""
        def _ui_clear():
            from System import Action
            from System.Collections.Generic import List
            from System.Threading.Tasks import Task, TaskScheduler
            from Microsoft.Web.WebView2.Core import CoreWebView2Cookie

            form, ui_wv = self._get_form_and_ui_wv()
            if form is None or ui_wv is None:
                return
            cm = None
            for t in self._tabs.values():
                if t["wv"] is not None and t["wv"].CoreWebView2 is not None:
                    cm = t["wv"].CoreWebView2.CookieManager
                    break
            if cm is None and ui_wv.CoreWebView2 is not None:
                cm = ui_wv.CoreWebView2.CookieManager
            if cm is None:
                return
            try:
                scheduler = TaskScheduler.FromCurrentSynchronizationContext()

                def _on_got(task):
                    try:
                        for c in task.Result:
                            cm.DeleteCookie(c)
                    except Exception:
                        pass
                    if reload_forum:
                        ftab = self._tabs.get("forum")
                        if ftab and ftab["ready"] and ftab["wv"] is not None and ftab["wv"].CoreWebView2 is not None:
                            ftab["wv"].CoreWebView2.Reload()

                cm.GetCookiesAsync("https://bbs.yamibo.com").ContinueWith(
                    Action[Task[List[CoreWebView2Cookie]]](_on_got),
                    scheduler,
                )
            except Exception as e:
                logger.debug(f"清除论坛 Cookie 跳过：{e}")

        self._run_on_ui(_ui_clear)

    def apply_forum_cookies(self, cookie_map, reload_forum=True):
        """将目标账号的 Cookie 注入 WebView2（清旧写新），使内置网页同步切换账号。"""
        if not cookie_map:
            return

        def _ui_apply():
            import System.Windows.Forms as WinForms
            from System import Action
            from System.Collections.Generic import List
            from System.Threading.Tasks import Task, TaskScheduler
            from Microsoft.Web.WebView2.Core import CoreWebView2Cookie

            form, ui_wv = self._get_form_and_ui_wv()
            if form is None or ui_wv is None:
                return

            cm = None
            for t in self._tabs.values():
                if t["wv"] is not None and t["wv"].CoreWebView2 is not None:
                    cm = t["wv"].CoreWebView2.CookieManager
                    break
            if cm is None and ui_wv.CoreWebView2 is not None:
                cm = ui_wv.CoreWebView2.CookieManager
            if cm is None:
                return

            def _inject_and_reload():
                for name, val in cookie_map.items():
                    try:
                        ck = cm.CreateCookie(str(name), str(val), "bbs.yamibo.com", "/")
                        cm.AddOrUpdateCookie(ck)
                    except Exception as e:
                        logger.debug(f"写入 Cookie {name} 跳过：{e}")
                if reload_forum:
                    ftab = self._tabs.get("forum")
                    if ftab and ftab["ready"] and ftab["wv"] is not None and ftab["wv"].CoreWebView2 is not None:
                        cur = (ftab.get("url") or "").lower()
                        if "action=login" in cur:
                            ftab["wv"].CoreWebView2.Navigate(FORUM_HOME_URL)
                        else:
                            ftab["wv"].CoreWebView2.Reload()

            try:
                scheduler = TaskScheduler.FromCurrentSynchronizationContext()

                def _on_got(task):
                    try:
                        for c in task.Result:
                            cm.DeleteCookie(c)
                    except Exception:
                        pass
                    if self._pending_nav_timer is not None:
                        try:
                            self._pending_nav_timer.Stop()
                            self._pending_nav_timer.Dispose()
                        except Exception:
                            pass
                        self._pending_nav_timer = None
                    timer = WinForms.Timer()
                    timer.Interval = 120

                    def _on_tick(s, e):
                        try:
                            timer.Stop()
                            timer.Dispose()
                        except Exception:
                            pass
                        if self._pending_nav_timer is timer:
                            self._pending_nav_timer = None
                        _inject_and_reload()

                    timer.Tick += _on_tick
                    self._pending_nav_timer = timer
                    timer.Start()

                cm.GetCookiesAsync("https://bbs.yamibo.com").ContinueWith(
                    Action[Task[List[CoreWebView2Cookie]]](_on_got),
                    scheduler,
                )
            except Exception as e:
                logger.debug(f"注入论坛 Cookie 异常：{e}")
                _inject_and_reload()

        self._run_on_ui(_ui_apply)

    def map_local_background_url(self, abs_path):
        """通过 WebView2 进程内 WebResourceRequested 流式直读本地原图/动图/视频（零端口、零压缩、无 2MB 限制，支持视频 Range 播放）。"""
        if os.name != "nt" or not abs_path or not os.path.isfile(abs_path):
            return ""
        self._bg_mapped_path = os.path.abspath(abs_path)
        filename = os.path.basename(abs_path)
        result_box = {"url": ""}

        def _ui_map():
            _, ui_wv = self._get_form_and_ui_wv()
            if ui_wv is None or ui_wv.CoreWebView2 is None:
                return
            try:
                if not self._bg_filter_installed:
                    from System.IO import FileMode, FileAccess, FileShare, FileStream, MemoryStream
                    from Microsoft.Web.WebView2.Core import CoreWebView2WebResourceContext

                    core = ui_wv.CoreWebView2
                    core.AddWebResourceRequestedFilter("https://yufi-bg.local/*", CoreWebView2WebResourceContext.All)

                    mime_map = {
                        ".jpg": "image/jpeg",
                        ".jpeg": "image/jpeg",
                        ".png": "image/png",
                        ".gif": "image/gif",
                        ".webp": "image/webp",
                        ".apng": "image/apng",
                        ".avif": "image/avif",
                        ".bmp": "image/bmp",
                        ".mp4": "video/mp4",
                        ".webm": "video/webm",
                    }

                    def _on_bg_request(sender, args):
                        try:
                            cur_path = self._bg_mapped_path
                            if not cur_path or not os.path.isfile(cur_path):
                                args.Response = core.Environment.CreateWebResourceResponse(None, 404, "Not Found", "")
                                return
                            ext = os.path.splitext(cur_path)[1].lower()
                            ctype = mime_map.get(ext) or mimetypes.guess_type(cur_path)[0] or "application/octet-stream"
                            total_size = os.path.getsize(cur_path)

                            range_header = ""
                            try:
                                if args.Request.Headers.Contains("Range"):
                                    range_header = str(args.Request.Headers.GetHeader("Range") or "")
                            except Exception:
                                pass

                            m = re.match(r"bytes=(\d*)-(\d*)", range_header.strip()) if range_header else None
                            if m and total_size > 0:
                                start = int(m.group(1)) if m.group(1) else 0
                                end = int(m.group(2)) if m.group(2) else (total_size - 1)
                                start = max(0, min(start, total_size - 1))
                                end = max(start, min(end, total_size - 1))
                                length = end - start + 1
                                with open(cur_path, "rb") as f:
                                    f.seek(start)
                                    chunk = f.read(length)
                                ms = MemoryStream(chunk)
                                headers = (
                                    f"Content-Type: {ctype}\r\n"
                                    f"Accept-Ranges: bytes\r\n"
                                    f"Content-Range: bytes {start}-{end}/{total_size}\r\n"
                                    f"Content-Length: {len(chunk)}\r\n"
                                    "Access-Control-Allow-Origin: *\r\n"
                                    "Cache-Control: no-store"
                                )
                                args.Response = core.Environment.CreateWebResourceResponse(ms, 206, "Partial Content", headers)
                            else:
                                fs = FileStream(cur_path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite)
                                headers = (
                                    f"Content-Type: {ctype}\r\n"
                                    f"Accept-Ranges: bytes\r\n"
                                    f"Content-Length: {total_size}\r\n"
                                    "Access-Control-Allow-Origin: *\r\n"
                                    "Cache-Control: no-store"
                                )
                                args.Response = core.Environment.CreateWebResourceResponse(fs, 200, "OK", headers)
                        except Exception as e:
                            logger.debug(f"提供本地背景资源失败：{e}")

                    core.WebResourceRequested += _on_bg_request
                    self._bg_filter_installed = True

                result_box["url"] = f"https://yufi-bg.local/{quote(filename)}?t={int(time.time() * 1000)}"
            except Exception as e:
                logger.warning(f"设置 WebView2 背景虚拟路径拦截失败：{e}")

        self._run_on_ui(_ui_map)
        return result_box["url"]

    def close(self):
        def _ui_close():
            import System.Drawing as Drawing
            import System.Windows.Forms as WinForms

            form, ui_wv = self._get_form_and_ui_wv()
            if form is None or ui_wv is None:
                return

            self._begin_atomic_layout(form, ui_wv)
            try:
                for tab in self._tabs.values():
                    if tab["wv"] is not None:
                        tab["wv"].Visible = False
                if self._splitter is not None:
                    self._splitter.Visible = False
                ui_wv.Dock = WinForms.DockStyle.Fill
                ui_wv.BringToFront()
                self._is_open = False
                self._suspended = False

                if self._expanded_for_browser and self._saved_form_size and form.WindowState == WinForms.FormWindowState.Normal:
                    w, h = self._saved_form_size
                    form.Size = Drawing.Size(w, h)
                    self._expanded_for_browser = False
            finally:
                self._end_atomic_layout(form)

            if self._on_state_change:
                threading.Thread(target=self._on_state_change, args=(False, self.current_url), daemon=True).start()

        self._run_on_ui(_ui_close)

    def suspend_for_overlay(self):
        """打开书库等全区毛玻璃面板时临时隐藏上方浏览器（保留标签页与滚动位置）。"""
        if not self._is_open or self._suspended:
            return False

        def _ui_suspend():
            import System.Windows.Forms as WinForms

            form, ui_wv = self._get_form_and_ui_wv()
            if form is None or ui_wv is None:
                return
            self._begin_atomic_layout(form, ui_wv)
            try:
                for tab in self._tabs.values():
                    if tab["wv"] is not None:
                        tab["wv"].Visible = False
                if self._splitter is not None:
                    self._splitter.Visible = False
                ui_wv.Dock = WinForms.DockStyle.Fill
                ui_wv.BringToFront()
                self._suspended = True
            finally:
                self._end_atomic_layout(form)

        self._run_on_ui(_ui_suspend)
        return True

    def resume_after_overlay(self):
        """收起书库面板后无缝恢复先前展开的内置浏览器标签页。"""
        if not self._suspended:
            return False

        def _ui_resume():
            import System.Windows.Forms as WinForms

            form, ui_wv = self._get_form_and_ui_wv()
            self._suspended = False
            if form is None or ui_wv is None or not self._is_open:
                return
            tab = self._tabs.get(self._active_tab)
            if tab is None or tab["wv"] is None:
                return
            self._begin_atomic_layout(form, ui_wv)
            try:
                splitter = self._ensure_splitter(form)
                for key, t in self._tabs.items():
                    if t["wv"] is not None:
                        t["wv"].Visible = (key == self._active_tab)
                ui_wv.Dock = WinForms.DockStyle.Bottom
                ui_wv.Height = self._compute_dock_pixels(form)
                splitter.Visible = True
                ui_wv.SendToBack()
                splitter.BringToFront()
                tab["wv"].BringToFront()
            finally:
                self._end_atomic_layout(form)

        self._run_on_ui(_ui_resume)
        return True

    def set_dock_height(self, physical_height):
        try:
            new_h = max(36, min(720, int(physical_height)))
        except (TypeError, ValueError):
            return
        if new_h == self._dock_phys_h and self._is_open and not self._suspended:
            return
        self._dock_phys_h = new_h
        if not self._is_open or self._suspended:
            return

        def _ui_resize():
            form, ui_wv = self._get_form_and_ui_wv()
            if form is None or ui_wv is None or not self._is_open:
                return
            target_h = self._compute_dock_pixels(form)
            if ui_wv.Height != target_h:
                ui_wv.Height = target_h

        self._run_on_ui(_ui_resize)

    def navigate(self, url):
        if not url:
            return
        self.open(url)

    def _active_core(self):
        tab = self._tabs.get(self._active_tab)
        if tab and tab["ready"] and tab["wv"] is not None and tab["wv"].CoreWebView2 is not None:
            return tab["wv"].CoreWebView2
        return None

    def go_back(self):
        def _ui_back():
            tab = self._tabs.get(self._active_tab)
            core = self._active_core()
            if core is not None and core.CanGoBack:
                if tab is not None:
                    tab["want_scroll_restore"] = True
                try:
                    core.ExecuteScriptAsync("window.__yufiSaveScroll && window.__yufiSaveScroll(true);")
                except Exception:
                    pass
                core.GoBack()
        self._run_on_ui(_ui_back)

    def go_forward(self):
        def _ui_fwd():
            tab = self._tabs.get(self._active_tab)
            core = self._active_core()
            if core is not None and core.CanGoForward:
                if tab is not None:
                    tab["want_scroll_restore"] = True
                try:
                    core.ExecuteScriptAsync("window.__yufiSaveScroll && window.__yufiSaveScroll(true);")
                except Exception:
                    pass
                core.GoForward()
        self._run_on_ui(_ui_fwd)

    def reload(self):
        def _ui_reload():
            core = self._active_core()
            if core is not None:
                core.Reload()
        self._run_on_ui(_ui_reload)

    def clear_cookies(self):
        def _ui_clear():
            _, ui_wv = self._get_form_and_ui_wv()
            targets = [t["wv"] for t in self._tabs.values() if t["wv"] is not None]
            targets.append(ui_wv)
            for wv in targets:
                try:
                    if wv is not None and wv.CoreWebView2 is not None:
                        wv.CoreWebView2.CookieManager.DeleteAllCookies()
                except Exception:
                    pass
        self._run_on_ui(_ui_clear)

    def sync_new_site_cookies(self, wait_timeout=0.5):
        """从共享 WebView2 CookieManager 读取 www.yamibo.com 正常会话 Cookie 并通知回调（回调绝不在 UI 线程执行）。"""
        if os.name != "nt" or self._on_new_site_cookies_ready is None:
            return False
        done = threading.Event()
        wait_mode = bool(wait_timeout and wait_timeout > 0)
        box = {"cookies": None}

        def _ui_sync():
            try:
                from System import Action
                from System.Collections.Generic import List
                from System.Threading.Tasks import Task, TaskScheduler
                from Microsoft.Web.WebView2.Core import CoreWebView2Cookie

                form, ui_wv = self._get_form_and_ui_wv()
                if form is None or ui_wv is None:
                    done.set()
                    return
                cm = None
                for t in self._tabs.values():
                    if t["wv"] is not None and t["wv"].CoreWebView2 is not None:
                        cm = t["wv"].CoreWebView2.CookieManager
                        break
                if cm is None and ui_wv.CoreWebView2 is not None:
                    cm = ui_wv.CoreWebView2.CookieManager
                if cm is None:
                    done.set()
                    return

                scheduler = TaskScheduler.FromCurrentSynchronizationContext()

                def _on_got_new_site(task):
                    try:
                        cookie_map = {}
                        for c in task.Result:
                            cookie_map[str(c.Name)] = str(c.Value)
                        if cookie_map:
                            box["cookies"] = cookie_map
                            if not wait_mode:
                                threading.Thread(
                                    target=self._on_new_site_cookies_ready,
                                    args=(cookie_map,),
                                    daemon=True,
                                ).start()
                    except Exception as e:
                        logger.debug(f"提取新站 Cookie 跳过：{e}")
                    finally:
                        done.set()

                cm.GetCookiesAsync("https://www.yamibo.com").ContinueWith(
                    Action[Task[List[CoreWebView2Cookie]]](_on_got_new_site),
                    scheduler,
                )
            except Exception as e:
                logger.debug(f"同步新站 Cookie 失败：{e}")
                done.set()

        self._run_on_ui(_ui_sync)
        if wait_mode:
            done.wait(timeout=float(wait_timeout))
            if box["cookies"]:
                self._on_new_site_cookies_ready(box["cookies"])
                return True
        return bool(box["cookies"])

    def _extract_cookies_async(self, bwv):
        if bwv is None or bwv.CoreWebView2 is None:
            return
        try:
            from System import Action
            from System.Collections.Generic import List
            from System.Threading.Tasks import Task, TaskScheduler
            from Microsoft.Web.WebView2.Core import CoreWebView2Cookie

            scheduler = TaskScheduler.FromCurrentSynchronizationContext()

            def _on_got_cookies(task):
                try:
                    cookie_list = task.Result
                    cookie_map = {}
                    for c in cookie_list:
                        cookie_map[str(c.Name)] = str(c.Value)
                    if self._on_cookies_ready and cookie_map:
                        threading.Thread(target=self._on_cookies_ready, args=(cookie_map,), daemon=True).start()
                except Exception as e:
                    logger.debug(f"提取内置浏览器 Cookie 跳过：{e}")

            bwv.CoreWebView2.CookieManager.GetCookiesAsync("https://bbs.yamibo.com").ContinueWith(
                Action[Task[List[CoreWebView2Cookie]]](_on_got_cookies),
                scheduler,
            )

            if self._on_new_site_cookies_ready:
                def _on_got_new_site_cookies(task):
                    try:
                        cookie_list = task.Result
                        cookie_map = {}
                        for c in cookie_list:
                            cookie_map[str(c.Name)] = str(c.Value)
                        if cookie_map:
                            threading.Thread(
                                target=self._on_new_site_cookies_ready,
                                args=(cookie_map,),
                                daemon=True,
                            ).start()
                    except Exception as e:
                        logger.debug(f"提取新站 Cookie 跳过：{e}")

                bwv.CoreWebView2.CookieManager.GetCookiesAsync("https://www.yamibo.com").ContinueWith(
                    Action[Task[List[CoreWebView2Cookie]]](_on_got_new_site_cookies),
                    scheduler,
                )
        except Exception as e:
            logger.debug(f"调用 CookieManager 失败：{e}")
