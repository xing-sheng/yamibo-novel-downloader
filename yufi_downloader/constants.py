CURRENT_VERSION = "4.2"
APP_BASE_NAME = "百合会小说下载器-yufi"
APP_DISPLAY_NAME = f"{APP_BASE_NAME}-{CURRENT_VERSION}"
NEW_SITE_MAX_WORKERS = 4
CONFIG_FILE = "config.json"

HELP_TEXT = f"""
{APP_DISPLAY_NAME}

新站文章：包含 novel/编号 即可（不限 http/https 或附带参数），例如 https://www.yamibo.com/novel/265599
论坛文章：包含 thread-编号、tid=编号 或 ptid=编号 即可（不限页码或额外参数），例如 https://bbs.yamibo.com/thread-537230-1-1.html

• 用户名和密码：仅论坛文章需要填写，下载新站文章可留空。
• 不识别目录：默认从作者前 3 篇发言识别目录，精确但可能被非目录链接误导漏章，遇到时可勾选。
• 隐藏浏览器：勾选后爬取论坛文章时不弹出浏览器窗口。
• 驱动自动管理：启动软件、切换浏览器或下载论坛前会自动匹配并更新驱动，通常无需手动干预。
• 浏览器卡顿：若抓取时持续转圈，可能是内存紧张或网络波动，建议稍后重试。
""".strip()

# 打包命令
# .\build_exe.ps1