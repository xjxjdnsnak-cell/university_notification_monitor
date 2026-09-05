#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
高校官网通知监控脚本

功能：定期访问学校官网通知页面，提取与特定关键词相关的最新通知，
     通过控制台打印、本地弹窗和QQ邮箱进行提醒，具备去重功能。

使用前请先安装依赖：
    pip install -r requirements.txt
    （等价于：pip install requests beautifulsoup4 lxml plyer）

支持的环境变量（覆盖脚本顶部的默认配置；凭据切勿写进源码提交到 git）：
    SMTP_SERVER / SMTP_PORT / SMTP_SENDER / SMTP_AUTH_CODE / SMTP_RECIPIENT
        QQ邮箱 SMTP 配置（发件人或收件人为空视为未配置邮件功能）
    SMTP_DISABLED=1
        完全禁用邮件，仅桌面/控制台提醒（同时不再提示"未配置邮箱"）
    MONITOR_KEYWORDS=词1,词2,...
        逗号分隔的关键词列表（覆盖默认 KEYWORDS）
    MONITOR_BASE_URL=https://example.edu.cn
        官网域名，用于补全相对链接（覆盖默认 BASE_URL）
    MONITOR_CHECK_INTERVAL=3600
        检查间隔秒数（覆盖默认 CHECK_INTERVAL）
    MONITOR_MAX_EMAILS_PER_ROUND=10
        单轮最多发送的邮件数（覆盖默认 MAX_EMAILS_PER_ROUND）
    HISTORY_FILE=/path/to/history.txt
        历史记录文件路径；默认与脚本同目录的 history.txt（不再依赖运行时工作目录）

作者：Li
日期：2026
"""

import codecs
import html
import os
import re
import smtplib
import ssl
import time
from pathlib import Path
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

# ============================================================================
# 配置区域（用户可根据需要修改以下配置）
# ============================================================================

# 目标通知列表页网址
TARGET_URL = "http://xcjwb.hfut.edu.cn/714/list.htm"


def _env_int(name, default):
    """
    读取整型环境变量，未设置或格式非法时回退到默认值。

    Args:
        name: 环境变量名
        default: 默认值

    Returns:
        整型配置值
    """
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_flag(name):
    """
    读取布尔型环境变量：取值 1/true/yes/on（不区分大小写）视为开启。

    Args:
        name: 环境变量名

    Returns:
        开启返回 True；未设置或其他取值返回 False
    """
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


def _env_keywords(name, default):
    """
    读取逗号分隔的关键词环境变量（自动去除各项首尾空白与空项）。

    Args:
        name: 环境变量名
        default: 未设置或为空白时使用的默认关键词列表

    Returns:
        关键词列表
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return list(default)
    return [part.strip() for part in raw.split(",") if part.strip()]


# 关键词列表（满足任一关键词即推送）；可用 MONITOR_KEYWORDS（逗号分隔）覆盖
KEYWORDS = _env_keywords(
    "MONITOR_KEYWORDS",
    ['2025级', '2025-2026', '生态环境系', '2026', '报名', '四、六级', '赛'])

# 脚本所在目录：历史记录等本机状态文件默认锚定在此，
# 不再依赖运行时工作目录（从任意目录启动脚本都读写同一份历史）
_SCRIPT_DIR = Path(__file__).resolve().parent


def _resolve_history_file():
    """
    历史记录文件路径：默认与脚本同目录（history.txt）；
    设置环境变量 HISTORY_FILE 时使用其指定的路径。
    """
    override = (os.environ.get("HISTORY_FILE") or "").strip()
    if override:
        return override
    return str(_SCRIPT_DIR / "history.txt")


# 历史记录文件路径（用于存储已推送的通知链接，实现去重）
HISTORY_FILE = _resolve_history_file()

# 历史文件行数上限：超过 HISTORY_MAX_LINES 行时，在下一次成功写入后只保留
# 最近 HISTORY_KEEP_LINES 行（链接按时间追加，文件尾部即最近记录），
# 防止历史文件无界增长拖慢加载与去重（每次触发只记录一次日志）
HISTORY_MAX_LINES = 10000
HISTORY_KEEP_LINES = 5000

# 请求头（伪装浏览器）
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# 学校官网域名（用于补全相对链接），例如 "https://xcjwb.hfut.edu.cn"
# 可用环境变量 MONITOR_BASE_URL 覆盖；
# 注意：留空时相对链接会被跳过并给出一次性提示，请务必配置为真实域名
BASE_URL = (os.environ.get("MONITOR_BASE_URL") or "").strip()

# 监控间隔时间（秒），默认1小时；可用 MONITOR_CHECK_INTERVAL 覆盖
CHECK_INTERVAL = _env_int("MONITOR_CHECK_INTERVAL", 3600)

# 单轮检查最多发送的邮件数（防止通知风暴触发邮箱频控/垃圾邮件判定；
# 超出部分本轮不发送、不写历史，留待下一轮自动重试）
# 可用 MONITOR_MAX_EMAILS_PER_ROUND 覆盖
MAX_EMAILS_PER_ROUND = _env_int("MONITOR_MAX_EMAILS_PER_ROUND", 10)

# 邮件总开关：SMTP_DISABLED=1 时完全禁用邮件（仅桌面/控制台提醒），
# 视为"有意不发送"，通知照常弹窗并按已交付记录，且不再提示未配置邮箱
SMTP_DISABLED = _env_flag("SMTP_DISABLED")


# QQ邮箱配置（用于发送通知邮件）
# 安全提示：授权码属于长期有效凭据，切勿写进源码提交到 git。
# 推荐通过环境变量提供：SMTP_SERVER / SMTP_PORT / SMTP_SENDER / SMTP_AUTH_CODE / SMTP_RECIPIENT。
# 下面的字典仍可直接编辑（作为环境变量未设置时的缺省值），但提交前请确认为空。
EMAIL_CONFIG = {
    "smtp_server": os.environ.get("SMTP_SERVER", ""),
    "smtp_port": _env_int("SMTP_PORT", 465),
    "sender": os.environ.get("SMTP_SENDER", ""),
    "auth_code": os.environ.get("SMTP_AUTH_CODE", ""),
    "recipient": os.environ.get("SMTP_RECIPIENT", ""),
}


def is_email_configured():
    """
    邮件功能是否已配置：发件人与收件人均非空（且发件人不是占位符）。

    启动横幅与 send_email 的未配置判断共用此谓词，避免"横幅显示已启用、
    实际发送却按未配置跳过"的口径不一致。

    Returns:
        已配置返回 True；否则 False
    """
    sender = EMAIL_CONFIG.get("sender", "") or ""
    recipient = EMAIL_CONFIG.get("recipient", "") or ""
    if not sender or not recipient:
        return False
    return sender != "your_qq_number@qq.com"


# ============================================================================
# 通用安全工具函数
# ============================================================================

# 邮件头中不允许出现的控制字符（C0 控制字符 0x00-0x1F 以及 DEL 0x7F）
_HEADER_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

# “BASE_URL 未配置”提示是否已展示过（避免刷屏）
_base_url_warning_shown = False

# “页面结构可能不匹配”提示是否已展示过（每次运行最多一次）
_zero_match_warning_shown = False

# “站点未返回验证头”提示是否已展示过（每次运行最多一次）
_no_validator_warning_shown = False


def sanitize_header_value(value):
    """
    去除字符串中的 C0 控制字符（含 \\r \\n），防止 SMTP 邮件头注入。

    Args:
        value: 原始字符串

    Returns:
        去除控制字符后的字符串
    """
    if not isinstance(value, str):
        value = "" if value is None else str(value)
    return _HEADER_CONTROL_CHARS_RE.sub("", value)


def is_safe_http_url(url):
    """
    校验 URL 是否为可安全使用的 http/https 绝对链接。

    Args:
        url: 待校验的 URL 字符串

    Returns:
        合法返回 True；空值、非 http/https 协议（如 javascript:）、
        缺少主机名等一律返回 False
    """
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def warn_missing_base_url_once():
    """
    当出现相对链接但 BASE_URL 未配置时，只提示一次用户去配置 BASE_URL。
    """
    global _base_url_warning_shown
    if not _base_url_warning_shown:
        _base_url_warning_shown = True
        print("[警告] 检测到相对链接，但 BASE_URL 未配置，相关通知将被跳过。")
        print("       请在脚本顶部把 BASE_URL 配置为官网域名（如 https://xcjwb.hfut.edu.cn）。")


def _is_relative_link(link):
    """
    判断链接是否为不带协议与主机的相对链接（需要 BASE_URL 补全）。
    """
    parsed = urlparse(link)
    return not parsed.scheme and not parsed.netloc


def _warn_zero_match_once():
    """
    两种列表选择器均未匹配到任何条目时，一次性提示页面结构可能不匹配，
    避免每轮静默地"解析到 0 条通知"让用户误以为一切正常（每次运行最多一次）。
    """
    global _zero_match_warning_shown
    if _zero_match_warning_shown:
        return
    _zero_match_warning_shown = True
    print("[警告] 列表页解析到 0 条通知：页面结构可能不匹配"
          "（请检查 parse 选择器或 TARGET_URL 是否正确）")


# ============================================================================
# 数据抓取模块
# ============================================================================

# Content-Type 头中的 charset 声明（如 "text/html; charset=GBK"）
_CONTENT_TYPE_CHARSET_RE = re.compile(
    r'charset\s*=\s*["\']?([A-Za-z0-9._\-+]+)', re.IGNORECASE)


def _is_known_encoding(name):
    """
    检查编码名称是否为 Python 可识别的合法 codec。

    Args:
        name: 编码名称（如 "gbk"、"utf-8"），可为 None

    Returns:
        合法返回 True；None、空串或未知名称返回 False
    """
    if not name:
        return False
    try:
        codecs.lookup(name)
        return True
    except (LookupError, TypeError, ValueError):
        return False


def _resolve_response_encoding(response):
    """
    确定响应正文的解码编码，按优先级：
    1. HTTP Content-Type 头声明的 charset（服务器声明最权威）；
    2. apparent_encoding（对响应体做内容探测，可识别未声明编码的页面）；
    3. 回退 utf-8。

    旧实现"先把整个响应体按 GBK 试解码"的启发式已废弃：GBK 对大多数
    字节序列合法，UTF-8 页面会"试解码成功"并产出乱码。

    Args:
        response: requests.Response（或兼容）对象

    Returns:
        编码名称字符串
    """
    headers = getattr(response, "headers", None) or {}
    content_type = headers.get("Content-Type", "") or ""
    match = _CONTENT_TYPE_CHARSET_RE.search(content_type)
    if match and _is_known_encoding(match.group(1)):
        return match.group(1)

    apparent = getattr(response, "apparent_encoding", None)
    if _is_known_encoding(apparent):
        return apparent

    return "utf-8"


def _request_text(url, extra_headers=None):
    """
    发送 GET 请求并把响应正文按正确编码解码为文本（列表页与详情页共用）。

    Args:
        url: 目标网页URL
        extra_headers: 附加请求头（如条件请求 If-None-Match），可为 None

    Returns:
        (text, response) 元组：text 为解码后的正文，response 为原始响应
        对象（供调用方读取状态码/响应头）；请求失败时返回 (None, None)
    """
    headers = dict(HEADERS)
    if extra_headers:
        headers.update(extra_headers)

    try:
        response = requests.get(url, headers=headers, timeout=10)
        response.raise_for_status()

        # 按正确编码解码（见 _resolve_response_encoding，不再"先试 GBK"）
        response.encoding = _resolve_response_encoding(response)
        return response.text, response

    except requests.exceptions.Timeout:
        print("[错误] 请求超时，请检查网络连接或目标URL是否可访问")
    except requests.exceptions.HTTPError as e:
        print(f"[错误] HTTP错误: {e}")
    except requests.exceptions.RequestException as e:
        print(f"[错误] 网络请求失败: {e}")

    return None, None


def get_html(url):
    """
    发送HTTP请求获取网页内容

    Args:
        url: 目标网页URL

    Returns:
        网页HTML内容字符串，失败返回None
    """
    text, _response = _request_text(url)
    return text


def _etag_store_path():
    """
    条件请求验证头 sidecar 文件路径：与 history.txt 同目录同名，
    扩展名替换为 .etag（如 history.txt → history.etag）。

    Returns:
        sidecar 文件路径字符串
    """
    directory = os.path.dirname(HISTORY_FILE)
    root, _ext = os.path.splitext(os.path.basename(HISTORY_FILE))
    name = (root or "history") + ".etag"
    return os.path.join(directory, name) if directory else name


def _load_conditional_headers():
    """
    读取上一轮列表页响应缓存的 ETag / Last-Modified（条件请求验证头）。

    sidecar 文件缺失属正常情况（首次运行）；文件损坏、不可读等任何
    异常都只降级为"不携带条件请求头"，绝不影响主流程。

    Returns:
        dict，形如 {"etag": "...", "last_modified": "..."}；
        无可用缓存时返回空 dict
    """
    result = {}
    try:
        with open(_etag_store_path(), "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or ":" not in line:
                    continue
                key, _, value = line.partition(":")
                key = key.strip().lower()
                if key == "etag":
                    result["etag"] = value.strip()
                elif key == "last-modified":
                    result["last_modified"] = value.strip()
    except FileNotFoundError:
        pass  # 首次运行尚无缓存，属正常情况
    except Exception as e:
        # 文件损坏/占用/编码异常等：优雅降级为无条件请求
        print(f"[警告] 读取条件请求缓存失败（忽略，不影响本轮检查）: {e}")
    return result


def _save_conditional_headers(response):
    """
    保存列表页响应中的 ETag / Last-Modified 到 sidecar 文件，供下一轮
    携带 If-None-Match / If-Modified-Since 发起条件请求。

    站点不返回任何验证头时，一次性提示条件请求不可用（否则 304 支持会
    静默失效，用户无从得知为什么流量没有节省）。任何写入异常都只告警，
    绝不影响主流程（下轮退化为无条件全量请求）。

    Args:
        response: 列表页的 requests.Response（或兼容）对象
    """
    global _no_validator_warning_shown
    try:
        etag = response.headers.get("ETag", "") or ""
        last_modified = response.headers.get("Last-Modified", "") or ""
        if not etag and not last_modified:
            if not _no_validator_warning_shown:
                _no_validator_warning_shown = True
                print("[提示] 站点未返回 ETag/Last-Modified，无法使用条件请求，将全量抓取")
            return
        lines = []
        if etag:
            lines.append(f"ETag: {etag}")
        if last_modified:
            lines.append(f"Last-Modified: {last_modified}")
        with open(_etag_store_path(), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as e:
        print(f"[警告] 保存条件请求缓存失败（忽略，不影响本轮检查）: {e}")


def fetch_list_page(url):
    """
    抓取通知列表页（支持条件请求）。

    首次请求成功后把响应的 ETag / Last-Modified 缓存到 sidecar 文件
    （history.etag）；下一轮请求自动携带 If-None-Match / If-Modified-Since，
    服务器返回 304 时调用方可整体跳过解析，节省流量与 CPU。

    sidecar 读写异常时优雅降级为无条件全量请求，不影响主循环。
    仅列表页使用条件请求：详情页与列表页验证头互不通用，get_html
    （详情页抓取）不携带也不缓存验证头。

    Args:
        url: 列表页URL

    Returns:
        (html, not_modified) 元组：
        - 200：返回 (页面HTML字符串, False)，并缓存本次验证头
        - 304：返回 (None, True)，内容未变化，本轮无需解析
        - 请求失败：返回 (None, False)
    """
    cached = _load_conditional_headers()
    extra_headers = {}
    if cached.get("etag"):
        extra_headers["If-None-Match"] = cached["etag"]
    if cached.get("last_modified"):
        extra_headers["If-Modified-Since"] = cached["last_modified"]

    text, response = _request_text(url, extra_headers)
    if text is None:
        return None, False

    if response.status_code == 304:
        return None, True

    _save_conditional_headers(response)
    return text, False


def get_notification_content(url):
    """
    获取通知详情页的内容
    
    Args:
        url: 通知详情页URL
    
    Returns:
        通知正文内容字符串，失败返回None
    """
    html = get_html(url)
    if not html:
        return None
    
    soup = BeautifulSoup(html, 'lxml')
    
    # 获取正文内容（根据页面结构调整选择器）
    content = soup.find('td', class_='content')
    if not content:
        content = soup.find('div', class_='article-content')
    if not content:
        content = soup.find('div', class_='content')
    if not content:
        content = soup.find('div', id='content')
    
    if content:
        # 提取纯文本，保留换行
        text = content.get_text(separator='\n', strip=True)
        return text
    
    return None


# ============================================================================
# 数据解析与筛选模块
# ============================================================================

def _legacy_list_pairs(soup):
    """
    旧版选择器：提取 class='articlelist1_a_title' 的锚点（部分老 CMS 列表页）。

    Returns:
        (标题, 链接) 元组列表（已剔除无标题或无链接的锚点）
    """
    pairs = []
    for item in soup.find_all('a', class_='articlelist1_a_title'):
        title = item.get_text(strip=True)
        link = item.get('href', '')
        if title and link:
            pairs.append((title, link))
    return pairs


# 明显不是通知条目的链接前缀（分页占位、邮件链接等）
_NON_NOTICE_LINK_PREFIXES = ('javascript:', 'mailto:')


def _wp_article_list_pairs(raw_items):
    """
    真实站点（博达/Navy CMS）列表条目提取：条目锚点不带任何 class。

    标题优先取 title 属性（锚点文本可能被截断为省略号），并过滤
    javascript:/mailto: 等明显非通知链接。

    Args:
        raw_items: soup.select('table.wp_article_list_table a[href]') 的结果

    Returns:
        (标题, 链接) 元组列表
    """
    pairs = []
    for item in raw_items:
        link = (item.get('href') or '').strip()
        if not link or link.lower().startswith(_NON_NOTICE_LINK_PREFIXES):
            continue
        title = (item.get('title') or '').strip() or item.get_text(strip=True)
        if title:
            pairs.append((title, link))
    return pairs


def parse_and_filter(html):
    """
    解析HTML内容，提取通知标题和链接，并进行关键词过滤

    兼容两种列表页结构：优先使用旧版 class 锚点选择器；一个锚点都匹配不到时，
    回退到真实站点（博达/Navy CMS）的 wp_article_list_table 表格结构。

    Args:
        html: 网页HTML内容

    Returns:
        过滤后的通知列表，每项为 (标题, 链接) 元组
    """
    soup = BeautifulSoup(html, 'lxml')
    notifications = []

    # 1. 条目选择：旧版选择器优先；未匹配到任何锚点时回退真实页面结构，
    #    两种选择器均未命中则一次性提示页面结构可能不匹配
    pairs = _legacy_list_pairs(soup)
    if not pairs:
        raw_items = soup.select('table.wp_article_list_table a[href]')
        if not raw_items:
            _warn_zero_match_once()
        pairs = _wp_article_list_pairs(raw_items)

    # 2. 轮级提示：页面有条目且存在相对链接、但 BASE_URL 未配置时统一提示
    #    一次（不再在逐条跳过时提示，也避免全绝对链接页面出现无意义告警）
    if pairs and not BASE_URL and any(_is_relative_link(link) for _t, link in pairs):
        warn_missing_base_url_once()

    for title, link in pairs:
        # 链接补全：相对链接拼接 BASE_URL 域名；
        # 带伪协议的链接（如 javascript:）不拼接，交由下方合法性校验拦截
        if _is_relative_link(link):
            if not BASE_URL:
                # BASE_URL 未配置已在轮级提示过，这里直接跳过该条
                continue
            link = BASE_URL.rstrip('/') + '/' + link.lstrip('/')

        # 最终 URL 合法性校验：仅接受 http/https 绝对链接，非法则跳过
        if not is_safe_http_url(link):
            print(f"[警告] 跳过非法链接（仅支持 http/https）: {link}")
            continue

        # 关键词过滤：检查标题是否包含任一关键词
        for keyword in KEYWORDS:
            if keyword in title:
                notifications.append((title, link))
                break

    return notifications


# ============================================================================
# 去重与推送模块
# ============================================================================

# 缓存的 SMTP 连接（同一轮通知内复用；轮末由 close_smtp_connection() 关闭）
_smtp_connection = None

# 本轮已成功发送的邮件数（用于单轮发送上限 MAX_EMAILS_PER_ROUND）
_round_sent_count = 0

# 本轮确认为"新通知"的条数（通过去重检查的条目，含推送成功与待重试的）
_round_new_count = 0

# 本轮因未配置邮箱而仅提醒、未记录历史的条数（轮末一次性提示用）
_unconfigured_email_skip_count = 0

# 历史去重缓存（set）：每轮由 _begin_round() 复位，首轮去重检查时从
# history.txt 一次性加载进内存（旧实现每条通知都全量重读文件并做 O(n)
# 线性扫描）；None 表示本轮尚未加载或本轮加载失败（fail-closed）
_history_links = None

# 本轮是否已尝试加载历史缓存（失败后保持 True，本轮后续通知全部跳过）
_history_loaded = False

# 历史文件当前非空行数（随 _history_links 一起加载/更新，用于超限裁剪判断）
_history_line_count = 0


def _begin_round():
    """
    一轮检查开始：复位本轮已发送邮件计数、新通知计数、未配置邮箱跳过
    计数与历史去重缓存（历史文件每轮重新加载一次，兼顾运行期间被外部
    修改的情形）。
    """
    global _round_sent_count, _round_new_count, _unconfigured_email_skip_count
    global _history_links, _history_loaded, _history_line_count
    _round_sent_count = 0
    _round_new_count = 0
    _unconfigured_email_skip_count = 0
    _history_links = None
    _history_loaded = False
    _history_line_count = 0


def _load_history_from_file():
    """
    读取历史记录文件，构建已推送链接的去重集合（每轮仅调用一次）。

    文件不存在时创建空文件并返回空集合（保持原有行为）。

    Returns:
        (sent_links, line_count) 元组：sent_links 为链接 set（O(1) 查询），
        line_count 为文件中非空行数

    Raises:
        OSError: 文件不可读时抛出（由调用方按 fail-closed 处理）
    """
    if not os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, 'w', encoding='utf-8') as f:
            pass
        return set(), 0

    with open(HISTORY_FILE, 'r', encoding='utf-8') as f:
        lines = [line.strip() for line in f if line.strip()]
    return set(lines), len(lines)


def _ensure_history_loaded():
    """
    确保本轮的去重缓存可用：每轮首次调用时把 history.txt 加载进内存
    set，之后去重为 O(1) 内存查询，不再逐条重读文件。

    fail-closed：读取失败时本轮保持未加载状态并返回 False，后续通知
    全部跳过，避免把历史通知当作新通知全量重发（邮件轰炸）。

    Returns:
        True 表示去重缓存可用；False 表示本轮读取失败，应跳过该通知
    """
    global _history_links, _history_loaded, _history_line_count
    if _history_links is not None:
        return True
    if _history_loaded:
        # 本轮已尝试加载且失败：fail-closed，本轮不再重试
        return False
    _history_loaded = True
    try:
        links, line_count = _load_history_from_file()
    except OSError as e:
        print(f"[错误] 读取历史记录失败，本轮跳过该通知（fail-closed）: {e}")
        return False
    _history_links = links
    _history_line_count = line_count
    return True


def _trim_history_file():
    """
    历史文件超过 HISTORY_MAX_LINES 行时只保留最近 HISTORY_KEEP_LINES 行
    （链接按时间追加，文件尾部即最近的记录）。

    裁剪只影响磁盘文件，不回缩本轮内存去重集合；读写失败仅告警。
    """
    global _history_line_count
    try:
        with open(HISTORY_FILE, 'r', encoding='utf-8') as f:
            lines = [line for line in f if line.strip()]
    except OSError as e:
        print(f"[警告] 读取历史记录进行裁剪失败（本轮跳过裁剪）: {e}")
        return
    keep = lines[-HISTORY_KEEP_LINES:]
    try:
        with open(HISTORY_FILE, 'w', encoding='utf-8') as f:
            f.writelines(keep)
        _history_line_count = len(keep)
        print(f"[提示] 历史记录已超过 {HISTORY_MAX_LINES} 行，"
              f"已裁剪为最近 {HISTORY_KEEP_LINES} 行")
    except OSError as e:
        print(f"[警告] 裁剪历史记录失败: {e}")


def _append_history_file(link):
    """
    把新链接追加到历史文件（格式不变：每行一个链接）。

    若追加后行数超过 HISTORY_MAX_LINES，则在本次成功写入后裁剪为
    最近 HISTORY_KEEP_LINES 行（每次触发只记录一次日志）。

    Args:
        link: 已成功推送的通知链接

    Returns:
        True 表示已写入历史文件；False 表示写入失败（仅告警，
        不影响发送结果，下轮重载历史后该链接会自动重试）
    """
    global _history_line_count
    try:
        with open(HISTORY_FILE, 'a', encoding='utf-8') as f:
            f.write(link + '\n')
    except OSError as e:
        print(f"[警告] 保存历史记录失败: {e}")
        return False
    _history_line_count += 1
    if _history_line_count > HISTORY_MAX_LINES:
        _trim_history_file()
    return True


def send_all_history():
    """
    一键发送所有历史通知（忽略去重限制）
    """
    print("正在获取所有历史通知...")
    
    html = get_html(TARGET_URL)
    if not html:
        print("获取页面失败")
        return
    
    notifications = parse_and_filter(html)
    if not notifications:
        print("未找到匹配关键词的通知")
        return
    
    print(f"找到 {len(notifications)} 条通知，开始发送...")
    
    try:
        for i, (title, link) in enumerate(notifications, 1):
            content = get_notification_content(link)
            if send_email(title, content, link):
                print(f"  [{i}/{len(notifications)}] 已发送: {title}")
            else:
                print(f"  [{i}/{len(notifications)}] 邮件未发送: {title}")
            time.sleep(0.5)  # 避免请求过快
    finally:
        # 批量发送结束：关闭复用的 SMTP 连接（异常路径也保证关闭）
        close_smtp_connection()
    
    print("全部发送完成")


def check_and_notify(title, link):
    """
    检查通知是否已推送过，若未推送则进行通知并保存记录

    去重基于每轮加载一次的内存 set（O(1) 查询）；发送成功后同时更新
    内存集合与历史文件。

    Args:
        title: 通知标题
        link: 通知链接

    Returns:
        True表示是新通知且已成功推送（此时才写入历史记录）；False表示是
        重复通知、非法链接、读取历史记录失败（fail-closed，本轮全部跳过）、
        达到单轮发送上限被截断，或发送失败（不写历史，留待下轮重试）
    """
    global _round_sent_count, _round_new_count

    # URL 合法性校验：非法链接不请求详情页、也不作为去重键写入历史
    if not is_safe_http_url(link):
        print(f"[警告] 链接非法，跳过该通知: {link}")
        return False

    # 加载历史去重缓存（每轮一次；读取失败 fail-closed 跳过本轮）
    if not _ensure_history_loaded():
        return False

    # 去重检查（内存 set，O(1)）
    if link in _history_links:
        return False

    # 通过去重检查即视为本轮新发现的通知（含被上限截断/发送失败待重试的）
    _round_new_count += 1

    # 单轮发送上限：达到上限后本轮不再发送，也不写历史（下轮自动重试），
    # 避免通知风暴触发邮箱频控
    if _round_sent_count >= MAX_EMAILS_PER_ROUND:
        print(f"[提示] 已达单轮发送上限（{MAX_EMAILS_PER_ROUND} 条），本轮跳过: {title}（下轮自动重试）")
        return False

    # 获取通知正文内容
    content = get_notification_content(link)

    # 发现新通知，发送通知；仅发送成功才写入历史（失败留待下轮重试）
    if not send_notification(title, link, content):
        return False

    # 发送成功：计入本轮已发送数
    _round_sent_count += 1

    # 更新内存去重集合（本轮内同链接重复出现时直接命中）
    _history_links.add(link)

    # 保存新链接到历史文件（超过上限时在本次成功写入后裁剪）
    _append_history_file(link)

    return True


def build_email_message(title, content, link):
    """
    构建通知邮件的 MIME 消息（Subject 与正文均做注入防护）

    Args:
        title: 通知标题（去除控制字符进 Subject；HTML 转义进正文）
        content: 通知正文内容（HTML 转义后进正文）
        link: 通知链接（仅 http/https 渲染为 <a>，否则降级为纯文本）

    Returns:
        构建好的 MIMEMultipart 邮件对象
    """
    msg = MIMEMultipart('alternative')
    # 邮件头注入防护：Subject 中的 \r \n 等控制字符会导致伪造邮件头
    msg['Subject'] = f"【通知】{sanitize_header_value(title)}"
    msg['From'] = EMAIL_CONFIG["sender"]
    msg['To'] = EMAIL_CONFIG["recipient"]

    # HTML 注入防护：标题/正文均来自被监控网页，必须转义后再进入邮件 HTML
    safe_title = html.escape(title if isinstance(title, str) else str(title))
    safe_content = html.escape(content) if content else '无法获取正文内容'

    # 链接 scheme 白名单：非 http/https 不生成 <a>，降级为纯文本展示
    if is_safe_http_url(link):
        safe_link = html.escape(link, quote=True)
        link_html = f'<p><a href="{safe_link}">查看原文链接</a></p>'
    else:
        link_html = f'<p>原文链接: {html.escape(link if isinstance(link, str) else "")}</p>'

    # 构建邮件正文
    html_content = f"""
    <html>
    <body>
        <h2>{safe_title}</h2>
        {link_html}
        <hr/>
        <pre>{safe_content}</pre>
    </body>
    </html>
    """

    msg.attach(MIMEText(html_content, 'html', 'utf-8'))
    return msg


def _connect_smtp():
    """
    新建 SMTP 连接并完成 TLS 握手与登录。

    Returns:
        已登录、可直接 sendmail 的 SMTP 连接对象
    """
    # 465 端口使用 SMTP_SSL；其他端口先连接再 STARTTLS。
    # 两种方式均传入 ssl.create_default_context() 以校验服务器证书，
    # 防止授权码与邮件内容被中间人截获。
    port = int(EMAIL_CONFIG.get("smtp_port", 465))
    context = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(EMAIL_CONFIG["smtp_server"], port,
                                  context=context, timeout=10)
    else:
        server = smtplib.SMTP(EMAIL_CONFIG["smtp_server"], port, timeout=10)
        server.starttls(context=context)
    server.login(EMAIL_CONFIG["sender"], EMAIL_CONFIG["auth_code"])
    return server


def _get_smtp_connection():
    """
    获取可复用的 SMTP 连接：优先复用缓存连接（noop() 轻量探活），
    探活失败或无缓存时新建连接并登录。

    Returns:
        已登录、可直接 sendmail 的 SMTP 连接对象
    """
    global _smtp_connection
    if _smtp_connection is not None:
        try:
            _smtp_connection.noop()  # 轻量探活：连接已被服务器关闭时会抛异常
            return _smtp_connection
        except Exception:
            # 缓存连接已失效：尽力关闭后丢弃，走重建流程
            try:
                _smtp_connection.close()
            except Exception:
                pass
            _smtp_connection = None

    server = _connect_smtp()
    _smtp_connection = server
    return server


def close_smtp_connection():
    """
    关闭并清空缓存的 SMTP 连接（每轮通知结束时调用，异常路径下也安全）。
    """
    global _smtp_connection
    if _smtp_connection is not None:
        try:
            _smtp_connection.quit()
        except Exception:
            pass
        _smtp_connection = None


def send_email(title, content, link):
    """
    通过QQ邮箱发送通知邮件（同一轮通知内复用 SMTP 连接，轮末统一关闭）

    Args:
        title: 通知标题
        content: 通知正文内容
        link: 通知链接

    Returns:
        True 表示邮件发送成功，或邮件被有意禁用（SMTP_DISABLED=1，视为已交付）；
        False 表示未配置邮箱或发送失败（调用方不应把该通知标记为已推送，
        留待下轮重试）。
    """
    global _unconfigured_email_skip_count

    if SMTP_DISABLED:
        # 显式禁用邮件：按设计视为已交付（仅桌面/控制台提醒），
        # 不再提示未配置邮箱
        return True

    if not is_email_configured():
        # 未配置邮箱不能假装发送成功：返回 False 让通知保持"未推送"状态
        #（下轮自动重试），避免通知被永久标记为已发送而丢失；
        # 用户由轮末的一次性汇总提示告知（见 _warn_unconfigured_email_round）
        _unconfigured_email_skip_count += 1
        print("[提示] 未配置QQ邮箱，跳过邮件发送")
        return False

    msg = build_email_message(title, content, link)

    try:
        # 连接复用：优先复用本轮已建立的连接（noop() 探活），失效则自动重建；
        # 新建连接时保持 TLS 证书校验（见 _connect_smtp）。
        server = _get_smtp_connection()
        server.sendmail(EMAIL_CONFIG["sender"],
                        EMAIL_CONFIG["recipient"], msg.as_string())

        print(f"[邮件] 已发送至 {EMAIL_CONFIG['recipient']}")
        return True

    except Exception as e:
        # 发送失败时丢弃缓存连接（连接可能已损坏），下次发送自动重建
        close_smtp_connection()
        print(f"[错误] 邮件发送失败: {e}")
        return False


def send_notification(title, link, content=None):
    """
    发送系统通知（QQ邮件 + 桌面弹窗）

    Args:
        title: 通知标题
        link: 通知链接
        content: 通知正文内容（可选）

    Returns:
        True 表示邮件已成功发送（或邮件被有意禁用，SMTP_DISABLED=1）；
        False 表示未配置邮箱或邮件发送失败（调用方不应把该通知标记为已推送）。
    """
    # 发送QQ邮件
    email_sent = send_email(title, content, link)

    # 桌面弹窗仅在通知"已交付"（邮件发送成功，或邮件被有意禁用）时触发；
    # 邮件未配置/发送失败时不弹窗，避免用户误以为已收到提醒
    #（通知不写历史，留待下轮重试）
    if email_sent or SMTP_DISABLED:
        # 尝试使用plyer发送系统弹窗通知
        try:
            from plyer import notification
            notification.notify(
                title="发现新通知",
                message=f"{title}\n点击查看详情",
                timeout=10
            )
            print(f"[通知] {title}")
        except ImportError:
            print("=" * 60)
            print("【发现新通知】")
            print(f"标题: {title}")
            print(f"链接: {link}")
            if content:
                print(f"内容预览: {content[:200]}...")
            print("=" * 60)
        except Exception as e:
            print(f"[通知] {title}")
    else:
        print(f"[提示] 邮件未发送成功，本轮不弹窗，该通知将留待下轮重试: {title}")

    return email_sent


# ============================================================================
# 主运行逻辑
# ============================================================================

def _warn_unconfigured_email_round():
    """
    轮末一次性提示：本轮有通知因邮箱未配置而仅提醒、未写入历史
    （这些通知下轮会自动重试，配置好邮箱后即恢复正常）。
    """
    count = _unconfigured_email_skip_count
    if count <= 0:
        return
    sender = EMAIL_CONFIG.get("sender", "") or ""
    if not sender or sender == "your_qq_number@qq.com":
        reason = "SMTP_SENDER 为空"
    else:
        reason = "SMTP_RECIPIENT 未配置"
    print(f"    [警告] 未配置邮箱（{reason}），本轮 {count} 条通知仅桌面提醒、未记录已推送")


def main():
    """
    主函数：持续监控学校官网通知页面
    """
    print("=" * 60)
    print("高校官网通知监控脚本已启动")
    print(f"监控目标: {TARGET_URL}")
    print(f"关键词: {', '.join(KEYWORDS)}")
    print(f"检查间隔: {CHECK_INTERVAL}秒 ({CHECK_INTERVAL // 60}分钟)")
    # 与 send_email 使用同一个"已配置"谓词（is_email_configured），
    # 避免横幅声称已启用、实际发送却按未配置跳过的自相矛盾
    if SMTP_DISABLED:
        print("邮件通知: 已禁用（SMTP_DISABLED=1，仅桌面/控制台提醒）")
    elif is_email_configured():
        print("邮件通知: 已启用")
    else:
        print("邮件通知: 未配置")
    print("=" * 60)
    print("按 Ctrl+C 可停止脚本")
    print()
    
    # 启动时发送通知邮件
    startup_content = f"""
    <html>
    <body>
        <h2>高校官网通知监控脚本已启动</h2>
        <p>监控目标: {TARGET_URL}</p>
        <p>关键词: {', '.join(KEYWORDS)}</p>
        <p>检查间隔: {CHECK_INTERVAL // 60} 分钟</p>
        <p>启动时间: {time.strftime('%Y-%m-%d %H:%M:%S')}</p>
        <hr/>
        <p>脚本正在后台运行，发现新通知会自动发送邮件提醒。</p>
    </body>
    </html>
    """
    send_email("监控脚本已启动", startup_content, TARGET_URL)
    
    while True:
        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 正在检查通知...")
        
        # 一轮检查开始：复位本轮发送计数（单轮发送上限用）
        _begin_round()
        
        try:
            # 1. 获取网页内容（条件请求：服务器返回 304 时本轮跳过解析）
            html, not_modified = fetch_list_page(TARGET_URL)

            if not_modified:
                # 服务器返回 304：列表页与上轮一致，跳过解析与去重检查
                print("    列表页内容未变化（HTTP 304），本轮跳过解析")
            elif html:
                # 2. 解析并筛选通知
                notifications = parse_and_filter(html)

                if notifications:
                    for title, link in notifications:
                        check_and_notify(title, link)

                    # 如实汇总：新通知数/成功推送数/待重试数
                    #（check_and_notify 返回 True 的条数 == _round_sent_count）
                    new_count = _round_new_count
                    pushed_count = _round_sent_count
                    pending_count = new_count - pushed_count
                    if new_count > 0:
                        print(f"    本次检查发现 {new_count} 条新通知，"
                              f"成功推送 {pushed_count} 条，"
                              f"{pending_count} 条待下轮重试")
                    else:
                        print("    本次检查无新通知")
                else:
                    print("    未找到匹配关键词的通知")
            else:
                print("    获取网页内容失败")

            # 轮末一次性提示：本轮有通知因未配置邮箱而未记录历史
            _warn_unconfigured_email_round()
        finally:
            # 一轮检查结束：关闭复用的 SMTP 连接（异常路径也保证关闭）
            close_smtp_connection()
        
        print(f"    下次检查时间: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(time.time() + CHECK_INTERVAL))}")
        print()
        
        # 等待下次检查
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    import sys
    
    if len(sys.argv) > 1 and sys.argv[1] == '--all':
        print("=" * 60)
        print("一键发送所有历史通知")
        print("=" * 60)
        send_all_history()
    else:
        try:
            main()
        except KeyboardInterrupt:
            print("\n脚本已停止")
