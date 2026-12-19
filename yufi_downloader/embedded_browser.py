import logging
import os
import threading

logger = logging.getLogger(__name__)

DEFAULT_BROWSE_URL = "https://bbs.yamibo.com/forum-49-1.html"
NEW_SITE_HOME_URL = "https://www.yamibo.com/site/novel"
FORUM_HOME_URL = "https://bbs.yamibo.com/forum-49-1.html"


class EmbeddedBrowserPanel:
    """在 pywebview 主 WinForms 窗口上半区挂载第二个共享环境的 Edge WebView2。

    - 收起状态：主 UI WebView 占满全屏（完整展示二次元背景图与底部控制坞）。
    - 展开状态：顶部为可自由浏览百合会的内置浏览器，中间为可拖拽分隔条，底部固定保留下载器控制栏。
    """

    def __init__(self, pywebview_window, on_url_change=None, on_cookies_ready=None, on_state_change=None):
        self._window = pywebview_window
        self._on_url_change = on_url_change
        self._on_cookies_ready = on_cookies_ready
        self._on_state_change = on_state_change

        self._lock = threading.Lock()
        self._bwv = None
        self._splitter = None
        self._ready = False
        self._initializing = False
        self._pending_url = None
        self._is_open = False
        self._current_url = ""
        self._dock_phys_h = 285
        self._saved_form_size = None
        self._expanded_for_browser = False

    @property
    def is_open(self):
        return self._is_open

    @property
    def current_url(self):
        return self._current_url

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
            dpi = getattr(form, "DeviceDpi", 96) or 96
            return max(1.0, float(dpi) / 96.0)
        except Exception:
            return 1.0

    def _compute_dock_pixels(self, form):
        max_allowed = max(220, int(form.ClientSize.Height * 0.65))
        return max(180, min(int(self._dock_phys_h), max_allowed))

    def open(self, url=None):
        explicit_url = (url or "").strip()
        target = explicit_url or self._current_url or DEFAULT_BROWSE_URL

        def _ui_open():
            import System.Drawing as Drawing
            import System.Windows.Forms as WinForms
            from Microsoft.Web.WebView2.WinForms import WebView2

            form, ui_wv = self._get_form_and_ui_wv()
            if form is None or ui_wv is None:
                return

            if not self._is_open:
                # 若当前窗口较矮，自动适度增高以提供舒适浏览视野（非最大化时）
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

            if self._bwv is None:
                bwv = WebView2()
                bwv.Dock = WinForms.DockStyle.Fill
                bwv.DefaultBackgroundColor = Drawing.Color.FromArgb(255, 20, 24, 36)

                splitter = WinForms.Splitter()
                splitter.Dock = WinForms.DockStyle.Bottom
                splitter.Height = 5
                splitter.BackColor = Drawing.Color.FromArgb(255, 42, 52, 78)

                form.Controls.Add(splitter)
                form.Controls.Add(bwv)
                self._bwv = bwv
                self._splitter = splitter

                def _on_ready(sender, args):
                    self._initializing = False
                    if not args.IsSuccess:
                        logger.error(f"内置浏览面板初始化失败：{args.InitializationException}")
                        return
                    self._ready = True
                    core = bwv.CoreWebView2

                    def _on_new_window(s, e):
                        try:
                            e.Handled = True
                            if e.Uri:
                                s.Navigate(e.Uri)
                        except Exception:
                            pass

                    def _on_source_changed(s, e):
                        try:
                            new_url = str(s.Source or "")
                            self._current_url = new_url
                            if self._on_url_change:
                                threading.Thread(target=self._on_url_change, args=(new_url,), daemon=True).start()
                        except Exception:
                            pass

                    def _on_nav_completed(s, e):
                        try:
                            cur = str(s.Source or "")
                            self._current_url = cur
                            if self._on_url_change:
                                threading.Thread(target=self._on_url_change, args=(cur,), daemon=True).start()
                            if "yamibo.com" in cur:
                                self._extract_cookies_async()
                        except Exception:
                            pass

                    core.NewWindowRequested += _on_new_window
                    core.SourceChanged += _on_source_changed
                    core.NavigationCompleted += _on_nav_completed

                    nav_to = self._pending_url or target
                    self._pending_url = None
                    core.Navigate(nav_to)

                bwv.CoreWebView2InitializationCompleted += _on_ready
                self._pending_url = target
                self._initializing = True
                env = ui_wv.CoreWebView2.Environment if ui_wv.CoreWebView2 is not None else None
                bwv.EnsureCoreWebView2Async(env)

            # 布局切换：底部固定下载器控制栏，上方全区为内置浏览器
            ui_wv.Dock = WinForms.DockStyle.Bottom
            ui_wv.Height = self._compute_dock_pixels(form)
            self._splitter.Visible = True
            self._bwv.Visible = True
            ui_wv.SendToBack()
            self._splitter.BringToFront()
            self._bwv.BringToFront()

            self._is_open = True
            if self._ready and self._bwv.CoreWebView2 is not None:
                if explicit_url and explicit_url != self._current_url:
                    self._bwv.CoreWebView2.Navigate(explicit_url)
                elif not self._current_url and target:
                    self._bwv.CoreWebView2.Navigate(target)
            else:
                self._pending_url = target

            if self._on_state_change:
                state_url = explicit_url or self._current_url or target
                threading.Thread(target=self._on_state_change, args=(True, state_url), daemon=True).start()

        self._run_on_ui(_ui_open)

    def close(self):
        def _ui_close():
            import System.Drawing as Drawing
            import System.Windows.Forms as WinForms

            form, ui_wv = self._get_form_and_ui_wv()
            if form is None or ui_wv is None:
                return

            if self._bwv is not None:
                self._bwv.Visible = False
            if self._splitter is not None:
                self._splitter.Visible = False
            ui_wv.Dock = WinForms.DockStyle.Fill
            ui_wv.BringToFront()
            self._is_open = False

            if self._expanded_for_browser and self._saved_form_size and form.WindowState == WinForms.FormWindowState.Normal:
                w, h = self._saved_form_size
                form.Size = Drawing.Size(w, h)
                self._expanded_for_browser = False

            if self._on_state_change:
                threading.Thread(target=self._on_state_change, args=(False, self._current_url), daemon=True).start()

        self._run_on_ui(_ui_close)

    def set_dock_height(self, physical_height):
        try:
            self._dock_phys_h = max(180, min(720, int(physical_height)))
        except (TypeError, ValueError):
            return
        if not self._is_open:
            return

        def _ui_resize():
            form, ui_wv = self._get_form_and_ui_wv()
            if form is None or ui_wv is None or not self._is_open:
                return
            ui_wv.Height = self._compute_dock_pixels(form)

        self._run_on_ui(_ui_resize)

    def navigate(self, url):
        if not url:
            return
        if not self._is_open:
            self.open(url)
            return

        def _ui_nav():
            if self._ready and self._bwv is not None and self._bwv.CoreWebView2 is not None:
                self._bwv.CoreWebView2.Navigate(url)
            else:
                self._pending_url = url

        self._run_on_ui(_ui_nav)

    def go_back(self):
        def _ui_back():
            if self._ready and self._bwv is not None and self._bwv.CoreWebView2 is not None and self._bwv.CoreWebView2.CanGoBack:
                self._bwv.CoreWebView2.GoBack()
        self._run_on_ui(_ui_back)

    def go_forward(self):
        def _ui_fwd():
            if self._ready and self._bwv is not None and self._bwv.CoreWebView2 is not None and self._bwv.CoreWebView2.CanGoForward:
                self._bwv.CoreWebView2.GoForward()
        self._run_on_ui(_ui_fwd)

    def reload(self):
        def _ui_reload():
            if self._ready and self._bwv is not None and self._bwv.CoreWebView2 is not None:
                self._bwv.CoreWebView2.Reload()
        self._run_on_ui(_ui_reload)

    def clear_cookies(self):
        def _ui_clear():
            _, ui_wv = self._get_form_and_ui_wv()
            for wv in (self._bwv, ui_wv):
                try:
                    if wv is not None and wv.CoreWebView2 is not None:
                        wv.CoreWebView2.CookieManager.DeleteAllCookies()
                except Exception:
                    pass
        self._run_on_ui(_ui_clear)

    def _extract_cookies_async(self):
        if not self._ready or self._bwv is None or self._bwv.CoreWebView2 is None:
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

            self._bwv.CoreWebView2.CookieManager.GetCookiesAsync("https://bbs.yamibo.com").ContinueWith(
                Action[Task[List[CoreWebView2Cookie]]](_on_got_cookies),
                scheduler,
            )
        except Exception as e:
            logger.debug(f"调用 CookieManager 失败：{e}")
