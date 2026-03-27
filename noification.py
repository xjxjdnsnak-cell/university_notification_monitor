#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
高校官网通知监控脚本

功能：定期访问学校官网通知页面，提取与特定关键词相关的最新通知，
     通过控制台打印、本地弹窗和QQ邮箱进行提醒，具备去重功能。

使用前请先安装依赖：
    pip install requests beautifulsoup4 lxml plyer

作者：Li
日期：2026
"""

import requests
import time
import os
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from bs4 import BeautifulSoup

# ============================================================================
# 配置区域（用户可根据需要修改以下配置）
# ============================================================================

# 目标通知列表页网址
TARGET_URL = "http://xcjwb.hfut.edu.cn/714/list.htm"

# 关键词列表（满足任一关键词即推送）
KEYWORDS = ['2025级', '2025-2026', '生态环境系', '2026', '报名', '四、六级', '赛']

# 历史记录文件名（用于存储已推送的通知链接，实现去重）
HISTORY_FILE = "history.txt"

# 请求头（伪装浏览器）
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# 学校官网域名（用于补全相对链接）
BASE_URL = "webside"

# 监控间隔时间（秒），默认1小时
CHECK_INTERVAL = 3600

# QQ邮箱配置（用于发送通知邮件）
EMAIL_CONFIG = {
    "smtp_server": "",
    "smtp_port": 465,
    "sender": "",
    "auth_code": "",
    "recipient": "",
}


# ============================================================================
# 数据抓取模块
# ============================================================================

def get_html(url):
    """
    发送HTTP请求获取网页内容
    
    Args:
        url: 目标网页URL
    
    Returns:
        网页HTML内容字符串，失败返回None
    """
    try:
        response = requests.get(url, headers=HEADERS, timeout=10)
        response.raise_for_status()
        
        # 自动检测编码，优先尝试GBK（多数高校官网使用）
        encoding = 'gbk'
        try:
            response.content.decode('gbk')
        except UnicodeDecodeError:
            encoding = 'utf-8'
        
        response.encoding = encoding
        return response.text
        
    except requests.exceptions.Timeout:
        print("[错误] 请求超时，请检查网络连接或目标URL是否可访问")
    except requests.exceptions.HTTPError as e:
        print(f"[错误] HTTP错误: {e}")
    except requests.exceptions.RequestException as e:
        print(f"[错误] 网络请求失败: {e}")
    
    return None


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

def parse_and_filter(html):
    """
    解析HTML内容，提取通知标题和链接，并进行关键词过滤
    
    Args:
        html: 网页HTML内容
    
    Returns:
        过滤后的通知列表，每项为 (标题, 链接) 元组
    """
    soup = BeautifulSoup(html, 'lxml')
    notifications = []
    
    # 选择器：查找所有 class_='articlelist1_a_title' 的标签
    items = soup.find_all('a', class_='articlelist1_a_title')
    
    for item in items:
        # 获取标题
        title = item.get_text(strip=True)
        if not title:
            continue
        
        # 获取链接
        link = item.get('href', '')
        if not link:
            continue
        
        # 链接补全：检查是否以http开头，若不是则拼接域名
        if not link.startswith('http'):
            link = BASE_URL.rstrip('/') + '/' + link.lstrip('/')
        
        # 关键词过滤：检查标题是否包含任一关键词
        for keyword in KEYWORDS:
            if keyword in title:
                notifications.append((title, link))
                break
    
    return notifications


# ============================================================================
# 去重与推送模块
# ============================================================================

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
    
    for i, (title, link) in enumerate(notifications, 1):
        content = get_notification_content(link)
        send_email(title, content, link)
        print(f"  [{i}/{len(notifications)}] 已发送: {title}")
        time.sleep(0.5)  # 避免请求过快
    
    print("全部发送完成")


def check_and_notify(title, link):
    """
    检查通知是否已推送过，若未推送则进行通知并保存记录
    
    Args:
        title: 通知标题
        link: 通知链接
    
    Returns:
        True表示是新通知并已推送，False表示是重复通知
    """
    # 确保历史记录文件存在
    if not os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, 'w', encoding='utf-8') as f:
            pass
    
    # 读取历史记录
    sent_links = []
    try:
        with open(HISTORY_FILE, 'r', encoding='utf-8') as f:
            sent_links = [line.strip() for line in f if line.strip()]
    except IOError as e:
        print(f"[警告] 读取历史记录失败: {e}")
    
    # 去重检查
    if link in sent_links:
        return False
    
    # 获取通知正文内容
    content = get_notification_content(link)
    
    # 发现新通知，发送通知
    send_notification(title, link, content)
    
    # 保存新链接到历史记录
    try:
        with open(HISTORY_FILE, 'a', encoding='utf-8') as f:
            f.write(link + '\n')
    except IOError as e:
        print(f"[警告] 保存历史记录失败: {e}")
    
    return True


def send_email(title, content, link):
    """
    通过QQ邮箱发送通知邮件
    
    Args:
        title: 通知标题
        content: 通知正文内容
        link: 通知链接
    """
    if not EMAIL_CONFIG["sender"] or EMAIL_CONFIG["sender"] == "your_qq_number@qq.com":
        print("[提示] 未配置QQ邮箱，跳过邮件发送")
        return
    
    try:
        msg = MIMEMultipart('alternative')
        msg['Subject'] = f"【通知】{title}"
        msg['From'] = EMAIL_CONFIG["sender"]
        msg['To'] = EMAIL_CONFIG["recipient"]
        
        # 构建邮件正文
        html_content = f"""
        <html>
        <body>
            <h2>{title}</h2>
            <p><a href="{link}">查看原文链接</a></p>
            <hr/>
            <pre>{content if content else '无法获取正文内容'}</pre>
        </body>
        </html>
        """
        
        msg.attach(MIMEText(html_content, 'html', 'utf-8'))
        
        # 发送邮件（使用port 587 + STARTTLS）
        server = smtplib.SMTP(EMAIL_CONFIG["smtp_server"], 587, timeout=10)
        server.starttls()
        server.login(EMAIL_CONFIG["sender"], EMAIL_CONFIG["auth_code"])
        server.sendmail(EMAIL_CONFIG["sender"], EMAIL_CONFIG["recipient"], msg.as_string())
        server.quit()
        
        print(f"[邮件] 已发送至 {EMAIL_CONFIG['recipient']}")
        
    except Exception as e:
        print(f"[错误] 邮件发送失败: {e}")


def send_notification(title, link, content=None):
    """
    发送系统通知
    
    Args:
        title: 通知标题
        link: 通知链接
        content: 通知正文内容（可选）
    """
    # 发送QQ邮件
    send_email(title, content, link)
    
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


# ============================================================================
# 主运行逻辑
# ============================================================================

def main():
    """
    主函数：持续监控学校官网通知页面
    """
    print("=" * 60)
    print("高校官网通知监控脚本已启动")
    print(f"监控目标: {TARGET_URL}")
    print(f"关键词: {', '.join(KEYWORDS)}")
    print(f"检查间隔: {CHECK_INTERVAL}秒 ({CHECK_INTERVAL // 60}分钟)")
    if EMAIL_CONFIG["sender"] != "your_qq_number@qq.com":
        print(f"邮件通知: 已启用")
    else:
        print(f"邮件通知: 未配置")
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
        
        # 1. 获取网页内容
        html = get_html(TARGET_URL)
        
        if html:
            # 2. 解析并筛选通知
            notifications = parse_and_filter(html)
            
            if notifications:
                new_count = 0
                for title, link in notifications:
                    if check_and_notify(title, link):
                        new_count += 1
                
                if new_count > 0:
                    print(f"    本次发现 {new_count} 条新通知")
                else:
                    print("    本次检查无新通知")
            else:
                print("    未找到匹配关键词的通知")
        else:
            print("    获取网页内容失败")
        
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
