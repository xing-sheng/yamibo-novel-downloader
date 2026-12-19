CURRENT_VERSION = "4.2"
APP_BASE_NAME = "百合会小说下载器-yufi"
APP_DISPLAY_NAME = f"{APP_BASE_NAME}-{CURRENT_VERSION}"
NEW_SITE_MAX_WORKERS = 4
CONFIG_FILE = "config.json"

HELP_TEXT = f"""
{APP_DISPLAY_NAME}

新站文章：包含 novel/编号 即可，例如 https://www.yamibo.com/novel/265599
论坛文章：包含 thread-编号、tid=编号 或 ptid=编号 即可，例如 https://bbs.yamibo.com/thread-537230-1-1.html

• 论坛登录：点击「内置网页登录」在官方页面完成登录，登录态自动保存，软件不接触也不存储任何明文密码。
• 不识别目录（仅论坛）：仅对论坛帖子生效（新站小说不受影响）。默认从作者前 3 篇发言识别目录，精确但可能被非目录链接误导漏章，遇到时可点亮此项。
• 新站下载：新站小说免登录，直接粘贴含 novel/编号 的目录页链接即可并发下载。
""".strip()

# 打包命令
# .\build_exe.ps1
