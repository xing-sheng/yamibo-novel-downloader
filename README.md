# 百合会小说下载器 (yufi 4.2)

支持从百合会新站（`www.yamibo.com/novel/...`）与百合会论坛（`bbs.yamibo.com`）下载小说，支持导出 **TXT** 与 **EPUB**（含封面与插图），内置真半透明毛玻璃自由拉伸界面、论坛前 3 篇发言目录精确识别、驱动自动匹配更新与中文友好报错。

## 目录结构

```text
.
├── yufi_downloader/         # 核心程序包（v4.2 模块化架构）
│   ├── app.py               # pywebview 窗口托管与前后端 API 桥接
│   ├── web/index.html       # 真半透明毛玻璃响应式前端界面（WebView2）
│   ├── constants.py         # 版本号、帮助文案等常量
│   ├── driver_update.py     # ChromeDriver / EdgeDriver 自动检测与按需更新
│   ├── error_messages.py    # 统一中文错误分类与友好提示
│   ├── epub_builder.py      # EPUB 生成模块
│   ├── forum.py             # 论坛爬取与目录精确提取
│   ├── login.py             # 论坛弹窗登录与登录态同步
│   ├── new_site.py          # 新站并发章节爬取
│   ├── ui_bridge.py         # 线程安全事件推送与确认弹窗桥接
│   ├── utils.py             # 浏览器探测、通用工具与配置读写
│   ├── start.py             # 脚本启动入口
│   └── resources/           # 界面背景图等静态资源
├── build_exe.py             # PyInstaller 打包脚本
├── build_exe.ps1            # Windows PowerShell 打包入口
├── config.example.json      # 配置文件模板（实际 config.json 已被 .gitignore 忽略）
├── requirements.txt         # 运行依赖
└── requirements-dev.txt     # 开发与打包依赖（含 PyInstaller）
```

## 环境准备与运行

建议使用 Python 3.11+（Windows 10/11 复用系统内置 Edge WebView2 渲染毛玻璃界面）：

```powershell
# 1. 创建并激活虚拟环境
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. 安装运行依赖（如 C 盘空间紧张可加 --no-cache-dir）
pip install --no-cache-dir -r requirements.txt

# 3. 启动程序
python .\yufi_downloader\start.py
```

### 浏览器驱动说明
- 启动软件与爬取论坛文章前会自动检测本机 Chrome / Edge 主版本与同级驱动是否匹配，不匹配或缺失时自动下载对应主版本的驱动。
- 也可以随时点击左上角 **「更新浏览器驱动」** 手动触发更新。

### 隐私与配置
- 首次运行会自动在当前目录生成 `config.json`（用于保存下载目录、偏好设置及论坛登录凭据）。
- `config.json` 已加入 `.gitignore`，**切勿将其提交到公开仓库**。

## 打包为 Windows EXE

```powershell
pip install --no-cache-dir -r requirements-dev.txt
.\build_exe.ps1
```

打包产物会输出至 `dist/`，建议通过 GitHub Releases 分发，不要直接提交至 Git 仓库。
