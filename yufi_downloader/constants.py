CURRENT_VERSION = "5.0"
APP_BASE_NAME = "百合会小说下载器-yufi"
APP_DISPLAY_NAME = f"{APP_BASE_NAME}-{CURRENT_VERSION}"
NEW_SITE_MAX_WORKERS = 4
CONFIG_FILE = "config.json"

HELP_TEXT = f"""
{APP_DISPLAY_NAME}

【快速上手】
1. 选择保存位置：点击主界面右侧的保存路径栏，选好存放小说的文件夹。
2. 打开百合会并登录：点击「打开百合会」直接在上方浏览新站或论坛；下载论坛帖子前先点「内置网页登录」（新站免登录）。
3. 填入链接开始下载：逛到小说目录页或论坛帖子时，点绿色识别条（或点亮「自动识别填充」自动填入，也可手动粘贴链接），选好 TXT / EPUB 后点「开始下载」。

【功能说明】
• 按目录 / 全楼层：仅对论坛帖子生效，新站小说不受影响。默认选中「按目录」，自动识别作者目录精准分章并过滤无关楼层；若遇到作者未更新目录或漏章，切到「全楼层」即可抓作者全部楼层。
• 账号与隐私安全：不保存任何明文密码，数据统一存放在 downloader_data 文件夹，支持多账号一键切换。
• 书库管理：点击右上角「书库」管理本地小说，支持新建文件夹拖拽整理及一键检测追更。
• 隐藏菜单：点击窗口右下角 ▾ 小角标可收起下方菜单。

【手动粘贴支持的链接格式】
• 新站文章：包含 novel/编号 即可，例如 https://www.yamibo.com/novel/265599
• 论坛文章：包含 thread-编号、tid=编号 或 ptid=编号 即可，例如 https://bbs.yamibo.com/thread-537230-1-1.html

Designed and developed by yufi
感谢百合会及各位百合作品作者、译者、同好 :)
""".strip()

# 打包命令
# .\build_exe.ps1
