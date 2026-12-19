from time import sleep

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

from .ui_bridge import update_status

def get_page_text(driver, limit=500):
    try:
        return driver.find_element(By.TAG_NAME, 'body').text.strip()[:limit]
    except Exception:
        return ""

def login_form_exists(driver):
    try:
        return bool(driver.find_elements(By.NAME, 'LoginForm[username]'))
    except Exception:
        return False

def first_visible(elements):
    for element in elements:
        try:
            if element.is_displayed() and element.is_enabled():
                return element
        except Exception:
            continue
    return None

def click_bbs_login_link(driver):
    candidates = [
        (By.CSS_SELECTOR, "ul.header-tool a[onclick*='showWindow'][href*='member.php?mod=logging'][href*='action=login']"),
        (By.CSS_SELECTOR, "a.oy_m_r_0[onclick*='showWindow'][href*='member.php?mod=logging'][href*='action=login']"),
        (By.LINK_TEXT, "登录"),
        (By.PARTIAL_LINK_TEXT, "登录"),
        (By.CSS_SELECTOR, "a[href*='member.php'][href*='logging'][href*='action=login']"),
    ]
    for by, value in candidates:
        try:
            element = first_visible(driver.find_elements(by, value))
            if element:
                driver.execute_script("arguments[0].scrollIntoView({block:'center'});", element)
                sleep(0.3)
                element.click()
                return
        except Exception:
            continue
    raise Exception("没有找到论坛右上角登录入口")

def fill_bbs_login_popup(driver, username, password):
    form = WebDriverWait(driver, 20).until(
        lambda d: first_visible(d.find_elements(By.CSS_SELECTOR, "form[name='login'][fwin='login']"))
    )

    username_input = first_visible(form.find_elements(By.CSS_SELECTOR, "input[name='username']"))
    password_input = first_visible(form.find_elements(By.CSS_SELECTOR, "input[name='password']"))
    if not username_input or not password_input:
        raise Exception("登录弹窗里没有找到用户名或密码输入框")

    username_input.clear()
    username_input.send_keys(username)
    password_input.clear()
    password_input.send_keys(password)

    cookie_checkbox = first_visible(form.find_elements(By.CSS_SELECTOR, "input[name='cookietime']"))
    if cookie_checkbox and not cookie_checkbox.is_selected():
        cookie_checkbox.click()

    submit_button = first_visible(form.find_elements(By.CSS_SELECTOR, "button[name='loginsubmit'][type='submit']"))
    if not submit_button:
        submit_button = first_visible(form.find_elements(By.CSS_SELECTOR, "button[type='submit'], input[type='submit']"))
    if not submit_button:
        raise Exception("登录弹窗里没有找到登录按钮")
    submit_button.click()

def login_bbs_with_popup(driver, username, password):
    update_status("正在打开论坛登录弹窗...")
    driver.get("https://bbs.yamibo.com/forum.php")
    WebDriverWait(driver, 20).until(EC.presence_of_element_located((By.TAG_NAME, 'body')))
    if not forum_login_required(driver) and not driver.find_elements(By.LINK_TEXT, "登录"):
        return
    click_bbs_login_link(driver)
    update_status("正在填写论坛登录弹窗...")
    fill_bbs_login_popup(driver, username, password)
    sleep(5)

def forum_login_required(driver):
    text = get_page_text(driver, 1200)
    login_markers = [
        "您尚未登录",
        "尚未登录",
        "请先登录",
        "现在将转入登录前页面",
        "如果您的浏览器没有自动跳转",
    ]
    return any(marker in text for marker in login_markers)

def wait_www_login_finished(driver, timeout=25):
    WebDriverWait(driver, timeout).until(
        lambda d: (not login_form_exists(d)) or ("user/login" not in d.current_url)
    )
    sleep(1)

def sync_forum_login(driver):
    update_status("正在同步论坛登录状态...")
    sync_urls = [
        "https://bbs.yamibo.com/forum.php",
        "https://bbs.yamibo.com/member.php?mod=logging&action=login",
    ]
    for sync_url in sync_urls:
        driver.get(sync_url)
        WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.TAG_NAME, 'body')))
        sleep(4)
        try:
            driver.refresh()
            WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.TAG_NAME, 'body')))
            sleep(2)
        except Exception:
            pass
        try:
            jump_links = []
            for link in driver.find_elements(By.TAG_NAME, "a"):
                href = (link.get_attribute("href") or "").lower()
                text = (link.text or "").strip()
                if "forum.php" in href or "login" in href or "跳转" in text or "链接" in text:
                    jump_links.append(link)
            if jump_links:
                jump_links[0].click()
                WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.TAG_NAME, 'body')))
                sleep(4)
        except Exception:
            pass
        if not forum_login_required(driver):
            return True
        sleep(3)
    return False
