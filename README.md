# 百合会小说下载器 (yufi 5.0)

支持从百合会新站（`www.yamibo.com/novel/...`）与百合会论坛（`bbs.yamibo.com`）下载小说，支持导出 **TXT** 与 **EPUB**（含原图封面与插图）。

**零外部浏览器、零 WebDriver 驱动、零明文密码存储**：采用 `pywebview`（Windows 内置 Edge WebView2）打造真半透明毛玻璃自由拉伸界面，支持**上下分屏内置浏览百合会（边逛边下，自动识别当前页链接并保留底部下载栏）**与内置网页登录持久化 Cookie，发给别人真正做到单文件 `.exe` 安全开箱即用。

## 目录结构

```text
.
├── yufi_downloader/         # 核心程序包（v5.0 模块化架构）
│   ├── app.py               # pywebview 窗口托管、内置网页登录、自定义背景流式加载与 API 桥接
│   ├── embedded_browser.py  # 上下分屏双标签 Edge WebView2 内置浏览器（新站 / 论坛）
│   ├── web/index.html       # 真半透明毛玻璃响应式前端界面（WebView2）
│   ├── constants.py         # 版本号、帮助文案等常量
│   ├── login.py             # 论坛纯 HTTP 静默登录、多账号 Cookie 持久化与 WebView2 注入
│   ├── forum.py             # 论坛纯 HTTP 高速爬取、智能目录识别与原图下载
│   ├── new_site.py          # 新站并发章节爬取与元数据/封面解析
│   ├── text_cleaner.py      # HTML 语义正文提取、逐章智能标题去重与 TXT 排版
│   ├── epub_builder.py      # 结构化 EPUB 压缩打包模块
│   ├── library.py           # 内置真实目录书库管理与智能追更检测
│   ├── error_messages.py    # 统一中文错误分类与友好提示
│   ├── ui_bridge.py         # 线程安全事件推送与确认弹窗桥接
│   ├── utils.py             # 链接归一化、通用工具与配置读写
│   ├── start.py             # 脚本启动入口
│   └── resources/           # 背景图与透明双百合应用图标 app.ico
├── build_exe.py             # PyInstaller 打包脚本
├── build_exe.ps1            # Windows PowerShell 打包入口
├── config.example.json      # 配置文件模板（config.json 与 forum_cookies.json 已被忽略）
├── requirements.txt         # 运行依赖（仅 requests / beautifulsoup4 / pywebview）
└── requirements-dev.txt     # 开发与打包依赖（含 PyInstaller）
```

## 环境准备与运行

建议使用 Python 3.11+（无需安装 ChromeDriver / EdgeDriver）：

```powershell
# 1. 创建并激活虚拟环境
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. 安装运行依赖（如 C 盘空间紧张可加 --no-cache-dir）
pip install --no-cache-dir -r requirements.txt

# 3. 启动程序
python .\yufi_downloader\start.py
```

## 隐私与配置
- 运行时所有本地数据统一保存在程序同目录的 `downloader_data/` 文件夹内（含 `config.json`、`forum_cookies.json`、`library.json`、`crawl_log.log` 与 `webview_data/` 浏览器缓存），方便绿色便携与一键清理。
- `downloader_data/` 及上述旧版文件均已加入 `.gitignore`，**分享或提交仓库时切勿附带该目录**。

## 打包为 Windows 单文件 EXE

```powershell
pip install --no-cache-dir -r requirements-dev.txt
.\build_exe.ps1
```

打包产物位于 `dist/`，**不再需要附带任何 `chromedriver.exe` 或 `msedgedriver.exe`**，单个 `.exe` 即可直接分发（建议通过 GitHub Releases 发布）。
