import json
import os
import re
import shutil
import sys
import logging

CONFIG_FILE = "config.json"
logger = logging.getLogger(__name__)


def resource_path(relative_path):
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(os.path.abspath('.'), relative_path)


def load_config():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    return {}


def save_config(config):
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(config, f, ensure_ascii=False, indent=2)


def clean_filename(filename):
    return re.sub(r'[\\/:*?"<>|]', '_', filename)


def cleanup_epub_temp_dirs(save_dir):
    for dirname in ("_epub_images", "_epub_covers"):
        path = os.path.join(save_dir, dirname)
        if os.path.isdir(path):
            try:
                shutil.rmtree(path)
                logger.info(f"已清理EPUB临时目录：{path}")
            except Exception as e:
                logger.warning(f"清理EPUB临时目录失败：{path} err={e}")
