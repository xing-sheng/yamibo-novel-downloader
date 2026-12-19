CURRENT_VERSION = "5.0"
APP_BASE_NAME = "百合会小说下载器-yufi"
APP_DISPLAY_NAME = f"{APP_BASE_NAME}-{CURRENT_VERSION}"
NEW_SITE_MAX_WORKERS = 4
CONFIG_FILE = "config.json"

HELP_TEXT = f"""
{APP_DISPLAY_NAME}

新站文章：包含 novel/编号 即可，例如 https://www.yamibo.com/novel/265599
论坛文章：包含 thread-编号、tid=编号 或 ptid=编号 即可，例如 https://bbs.yamibo.com/thread-537230-1-1.html

• 论坛登录：下载论坛帖子前需先登录。点击「内置网页登录」在上方百合会官方页面完成登录即可，软件不保存任何明文密码，登录态会自动保留。
• 边逛边下：点击「打开百合会」会在窗口上方展开内置网页，点亮「自动识别填充」后浏览到小说目录页或论坛帖子会自动替换下方链接。
• 按目录 / 全楼层：仅对论坛帖子生效，新站小说不受影响。默认选中「按目录」，自动识别作者目录以精准分章并过滤插画、碎碎念等无关楼层；若遇到作者未更新目录或下载结果异常漏章，切换到「全楼层」即可改为按作者全部楼层抓取。
• 新站下载：新站小说无需登录，直接浏览或粘贴含 novel/编号 的目录页链接即可高速并发下载。
• 书库管理：点击右上角「书库」可直接管理下载目录中的小说，支持对已记录原链接的书一键检测并追更。
• 隐藏菜单：点击窗口右下角 ▾ 小角标可收起下方菜单，方便大视野浏览网页与书库。

Designed and developed by yufi
感谢百合会及各位百合作品作者、译者、同好 :)
""".strip()

# 打包命令
# .\build_exe.ps1
