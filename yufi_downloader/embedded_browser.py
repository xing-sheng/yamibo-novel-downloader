import logging
import os
import threading

logger = logging.getLogger(__name__)

DEFAULT_BROWSE_URL = "https://bbs.yamibo.com/forum.php"
NEW_SITE_HOME_URL = "https://www.yamibo.com/site/novel"
FORUM_HOME_URL = "https://bbs.yamibo.com/forum.php"


class EmbeddedBrowserPanel:
    """在 pywebview 主 WinForms 窗口上半区挂载「顶部地址导航栏 + 共享环境 WebView2」。

    - 收起状态：主 UI WebView 占满全屏（完整展示二次元背景图与底部控制坞）。
    - 展开状态：最顶部为浏览器导航与地址栏，中间为内嵌百合会网页，下方为可拖拽分隔条与固定下载器控制栏。
    """

    def __init__(self, pywebview_window, on_url_change=None, on_cookies_ready=None, on_state_change=None):
        self._window = pywebview_window
        self._on_url_change = on_url_change
        self._on_cookies_ready = on_cookies_ready
        self._on_state_change = on_state_change

        self._top_bar = None
        self._url_box = None
        self._btn_back = None
        self._btn_fwd = None
        self._bwv = None
        self._splitter = None
        self._ready = False
        self._initializing = False
        self._pending_url = None
        self._is_open = False
        self._current_url = ""
        self._dock_phys_h = 220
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

    def _compute_dock_pixels(self, form):
        max_allowed = max(180, int(form.ClientSize.Height * 0.65))
        return max(150, min(int(self._dock_phys_h), max_allowed))

    def _build_top_address_bar(self, form):
        import System.Drawing as Drawing
        import System.Windows.Forms as WinForms

        scale = self._get_dpi_scale(form)
        bar_h = max(42, int(round(42 * scale)))
        btn_h = max(28, int(round(28 * scale)))
        pad_y = max(4, (bar_h - btn_h) // 2)

        bg_bar = Drawing.Color.FromArgb(255, 22, 27, 42)
        bg_btn = Drawing.Color.FromArgb(255, 36, 46, 70)
        bg_btn_hover = Drawing.Color.FromArgb(255, 58, 82, 128)
        bg_input = Drawing.Color.FromArgb(255, 13, 18, 30)
        border_col = Drawing.Color.FromArgb(255, 72, 90, 130)
        fg_white = Drawing.Color.FromArgb(255, 242, 246, 255)

        font_ui = Drawing.Font("Microsoft YaHei UI", 9.0)
        font_icon = Drawing.Font("Segoe UI Symbol", 10.0, Drawing.FontStyle.Bold)

        top_bar = WinForms.Panel()
        top_bar.Dock = WinForms.DockStyle.Top
        top_bar.Height = bar_h
        top_bar.BackColor = bg_bar
        top_bar.Padding = WinForms.Padding(8, pad_y, 8, pad_y)

        # 底部 1px 分隔线
        bottom_line = WinForms.Panel()
        bottom_line.Dock = WinForms.DockStyle.Bottom
        bottom_line.Height = 1
        bottom_line.BackColor = border_col
        top_bar.Controls.Add(bottom_line)

        layout = WinForms.TableLayoutPanel()
        layout.Dock = WinForms.DockStyle.Fill
        layout.RowCount = 1
        layout.ColumnCount = 7
        layout.BackColor = bg_bar
        layout.Margin = WinForms.Padding(0)
        layout.Padding = WinForms.Padding(0)

        col_styles = [
            WinForms.ColumnStyle(WinForms.SizeType.Absolute, max(36, int(round(36 * scale)))),  # ←
            WinForms.ColumnStyle(WinForms.SizeType.Absolute, max(36, int(round(36 * scale)))),  # →
            WinForms.ColumnStyle(WinForms.SizeType.Absolute, max(36, int(round(36 * scale)))),  # ↻
            WinForms.ColumnStyle(WinForms.SizeType.Absolute, max(62, int(round(62 * scale)))),  # 新站
            WinForms.ColumnStyle(WinForms.SizeType.Absolute, max(62, int(round(62 * scale)))),  # 论坛
            WinForms.ColumnStyle(WinForms.SizeType.Percent, 100.0),                             # 地址栏
            WinForms.ColumnStyle(WinForms.SizeType.Absolute, max(88, int(round(88 * scale)))),  # 收起浏览
        ]
        for cs in col_styles:
            layout.ColumnStyles.Add(cs)
        layout.RowStyles.Add(WinForms.RowStyle(WinForms.SizeType.Percent, 100.0))

        def make_btn(text, on_click, is_icon=False, margin_right=4):
            btn = WinForms.Button()
            btn.Text = text
            btn.Dock = WinForms.DockStyle.Fill
            btn.FlatStyle = WinForms.FlatStyle.Flat
            btn.FlatAppearance.BorderSize = 1
            btn.FlatAppearance.BorderColor = border_col
            btn.FlatAppearance.MouseOverBackColor = bg_btn_hover
            btn.FlatAppearance.MouseDownBackColor = Drawing.Color.FromArgb(255, 76, 141, 255)
            btn.BackColor = bg_btn
            btn.ForeColor = fg_white
            btn.Font = font_icon if is_icon else font_ui
            btn.Cursor = WinForms.Cursors.Hand
            btn.TabStop = False
            btn.Margin = WinForms.Padding(0, 0, margin_right, 0)
            btn.Click += lambda s, e: on_click()
            return btn

        btn_back = make_btn("←", self.go_back, is_icon=True)
        btn_fwd = make_btn("→", self.go_forward, is_icon=True)
        btn_reload = make_btn("↻", self.reload, is_icon=True, margin_right=6)
        btn_newsite = make_btn("新站", lambda: self.navigate(NEW_SITE_HOME_URL))
        btn_forum = make_btn("论坛", lambda: self.navigate(FORUM_HOME_URL), margin_right=6)
        btn_close = make_btn("收起浏览", self.close, margin_right=0)

        # 地址栏外框（1px 边框 + 深色内嵌感）
        url_border = WinForms.Panel()
        url_border.Dock = WinForms.DockStyle.Fill
        url_border.BackColor = border_col
        url_border.Padding = WinForms.Padding(1)
        url_border.Margin = WinForms.Padding(0, 0, 6, 0)

        url_wrap = WinForms.Panel()
        url_wrap.Dock = WinForms.DockStyle.Fill
        url_wrap.BackColor = bg_input

        url_box = WinForms.TextBox()
        url_box.BorderStyle = getattr(WinForms.BorderStyle, "None")
        url_box.BackColor = bg_input
        url_box.ForeColor = fg_white
        url_box.Font = font_ui
        url_box.Text = DEFAULT_BROWSE_URL
        url_box.Anchor = WinForms.AnchorStyles.Left | WinForms.AnchorStyles.Right

        def _center_url_box(sender=None, e=None):
            try:
                th = url_box.PreferredHeight
                y = max(1, (url_wrap.ClientSize.Height - th) // 2)
                w = max(20, url_wrap.ClientSize.Width - 16)
                url_box.Location = Drawing.Point(8, y)
                url_box.Width = w
            except Exception:
                pass

        url_wrap.Resize += _center_url_box

        def _on_url_keydown(sender, e):
            if e.KeyCode == WinForms.Keys.Enter:
                e.SuppressKeyPress = True
                raw = str(url_box.Text or "").strip()
                if raw:
                    if not raw.startswith(("http://", "https://")):
                        raw = "https://" + raw
                    self.navigate(raw)

        url_box.KeyDown += _on_url_keydown
        url_wrap.Controls.Add(url_box)
        url_border.Controls.Add(url_wrap)
        _center_url_box()

        layout.Controls.Add(btn_back, 0, 0)
        layout.Controls.Add(btn_fwd, 1, 0)
        layout.Controls.Add(btn_reload, 2, 0)
        layout.Controls.Add(btn_newsite, 3, 0)
        layout.Controls.Add(btn_forum, 4, 0)
        layout.Controls.Add(url_border, 5, 0)
        layout.Controls.Add(btn_close, 6, 0)

        top_bar.Controls.Add(layout)
        layout.BringToFront()

        self._top_bar = top_bar
        self._url_box = url_box
        self._btn_back = btn_back
        self._btn_fwd = btn_fwd
        return top_bar

    def _sync_address_bar(self, url):
        if self._url_box is not None and not self._url_box.IsDisposed:
            if not self._url_box.Focused:
                self._url_box.Text = url or ""
        if self._ready and self._bwv is not None and self._bwv.CoreWebView2 is not None:
            core = self._bwv.CoreWebView2
            if self._btn_back is not None and not self._btn_back.IsDisposed:
                self._btn_back.Enabled = bool(core.CanGoBack)
            if self._btn_fwd is not None and not self._btn_fwd.IsDisposed:
                self._btn_fwd.Enabled = bool(core.CanGoForward)

    def open(self, url=None):
        target = (url or "").strip() or self._current_url or DEFAULT_BROWSE_URL

        def _ui_open():
            import System.Drawing as Drawing
            import System.Windows.Forms as WinForms
            from Microsoft.Web.WebView2.WinForms import WebView2

            form, ui_wv = self._get_form_and_ui_wv()
            if form is None or ui_wv is None:
                return

            if not self._is_open:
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
                top_bar = self._build_top_address_bar(form)

                bwv = WebView2()
                bwv.Dock = WinForms.DockStyle.Fill
                bwv.DefaultBackgroundColor = Drawing.Color.FromArgb(255, 20, 24, 36)

                splitter = WinForms.Splitter()
                splitter.Dock = WinForms.DockStyle.Bottom
                splitter.Height = 5
                splitter.BackColor = Drawing.Color.FromArgb(255, 42, 52, 78)

                form.Controls.Add(top_bar)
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
                            self._sync_address_bar(new_url)
                            if self._on_url_change:
                                threading.Thread(target=self._on_url_change, args=(new_url,), daemon=True).start()
                        except Exception:
                            pass

                    def _on_nav_completed(s, e):
                        try:
                            cur = str(s.Source or "")
                            self._current_url = cur
                            self._sync_address_bar(cur)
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
                    self._sync_address_bar(nav_to)
                    core.Navigate(nav_to)

                bwv.CoreWebView2InitializationCompleted += _on_ready
                self._pending_url = target
                self._initializing = True
                env = ui_wv.CoreWebView2.Environment if ui_wv.CoreWebView2 is not None else None
                bwv.EnsureCoreWebView2Async(env)

            # 严格设置 WinForms Dock Z-order（索引大先停靠，索引 0 Fill 填满中间）：
            # 3: top_bar (Top), 2: ui_wv (Bottom), 1: splitter (Bottom), 0: bwv (Fill)
            ui_wv.Dock = WinForms.DockStyle.Bottom
            ui_wv.Height = self._compute_dock_pixels(form)
            self._top_bar.Visible = True
            self._splitter.Visible = True
            self._bwv.Visible = True

            form.Controls.SetChildIndex(self._bwv, 0)
            form.Controls.SetChildIndex(self._splitter, 1)
            form.Controls.SetChildIndex(ui_wv, 2)
            form.Controls.SetChildIndex(self._top_bar, 3)

            self._is_open = True
            if self._ready and self._bwv.CoreWebView2 is not None:
                if target:
                    self._sync_address_bar(target)
                    self._bwv.CoreWebView2.Navigate(target)
            else:
                self._pending_url = target
                self._sync_address_bar(target)

            if self._on_state_change:
                threading.Thread(target=self._on_state_change, args=(True, self._current_url or target), daemon=True).start()

        self._run_on_ui(_ui_open)

    def close(self):
        def _ui_close():
            import System.Drawing as Drawing
            import System.Windows.Forms as WinForms

            form, ui_wv = self._get_form_and_ui_wv()
            if form is None or ui_wv is None:
                return

            if self._top_bar is not None:
                self._top_bar.Visible = False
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
            self._dock_phys_h = max(150, min(720, int(physical_height)))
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
                self._sync_address_bar(url)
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
