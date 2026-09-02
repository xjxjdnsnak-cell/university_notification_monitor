#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
noification.py 的单元测试（完全离线：不发起网络请求、不发送邮件、不弹窗）。

运行：
    pytest -q
"""

import importlib
import os
import ssl
import sys
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import noification
from noification import (
    build_email_message,
    check_and_notify,
    is_safe_http_url,
    parse_and_filter,
    sanitize_header_value,
    send_email,
)


# 与线上选择器（a.articlelist1_a_title）兼容的最小 HTML 夹具
FIXTURE_HTML = """
<html><body>
  <a class="articlelist1_a_title" href="/714/2026/0901/item1.htm">关于2026年国庆节放假安排的通知</a>
  <a class="articlelist1_a_title" href="https://example.com/other.htm">与关键词完全无关的标题</a>
  <a class="articlelist1_a_title" href="javascript:void(0)">2026年竞赛报名通知</a>
  <a class="articlelist1_a_title" href="/714/2025/0930/item2.htm">生态环境系2025-2026学年评优通知</a>
  <a href="/714/noclass.htm">没有目标class的链接2026</a>
</body></html>
"""


@pytest.fixture(autouse=True)
def _offline_env(monkeypatch):
    """保证测试全程离线：清空邮件配置、使用可控 BASE_URL、复位一次性告警标志。"""
    monkeypatch.setattr(noification, "EMAIL_CONFIG", {
        "smtp_server": "",
        "smtp_port": 465,
        "sender": "",
        "auth_code": "",
        "recipient": "",
    })
    monkeypatch.setattr(noification, "BASE_URL", "https://xcjwb.hfut.edu.cn")
    monkeypatch.setattr(noification, "_base_url_warning_shown", False)
    # 复位 SMTP 连接复用/单轮发送计数状态，保证用例之间互不影响
    monkeypatch.setattr(noification, "_smtp_connection", None)
    monkeypatch.setattr(noification, "_round_sent_count", 0)
    # plyer 可能已安装：屏蔽桌面弹窗，保证测试全程无弹窗副作用
    try:
        from plyer import notification as _plyer_notification
        monkeypatch.setattr(_plyer_notification, "notify", lambda **kwargs: None)
    except ImportError:
        pass
    yield


def _html_body(msg):
    """提取 MIMEMultipart 中 text/html 部分的解码字符串。"""
    for part in msg.walk():
        if part.get_content_type() == "text/html":
            payload = part.get_payload(decode=True)
            if payload is None:
                return part.get_payload()
            return payload.decode(part.get_content_charset() or "utf-8")
    raise AssertionError("邮件中没有 text/html 部分")


# ---------------------------------------------------------------------------
# (a) parse_and_filter：标题/链接提取 + 关键词过滤 + URL 校验
# ---------------------------------------------------------------------------

def test_parse_and_filter_extracts_titles_links_and_filters():
    results = parse_and_filter(FIXTURE_HTML)
    titles = [t for t, _ in results]
    links = [l for _, l in results]

    # 命中关键词且 URL 合法的两条；无关标题被关键词过滤；
    # javascript: 链接被 scheme 校验跳过；无目标 class 的链接不被选取
    assert titles == [
        "关于2026年国庆节放假安排的通知",
        "生态环境系2025-2026学年评优通知",
    ]
    assert links == [
        "https://xcjwb.hfut.edu.cn/714/2026/0901/item1.htm",
        "https://xcjwb.hfut.edu.cn/714/2025/0930/item2.htm",
    ]


def test_parse_and_filter_joins_relative_links_with_base_url():
    html_doc = ('<html><body><a class="articlelist1_a_title" '
                'href="714/a.htm">2026年通知</a></body></html>')
    results = parse_and_filter(html_doc)
    assert results == [("2026年通知", "https://xcjwb.hfut.edu.cn/714/a.htm")]


# ---------------------------------------------------------------------------
# (b) Subject 邮件头注入防护
# ---------------------------------------------------------------------------

def test_sanitize_header_value_strips_crlf_and_c0_controls():
    assert sanitize_header_value("标题\r\nBcc: evil@example.com") == "标题Bcc: evil@example.com"
    assert sanitize_header_value("a\x00b\x1fc\x7fd") == "abcd"
    assert sanitize_header_value("正常标题") == "正常标题"


def test_subject_header_cannot_inject_headers():
    malicious = "正常标题\r\nBcc: attacker@example.com\r\nX-Evil: 1"
    msg = build_email_message(malicious, "正文", "https://xcjwb.hfut.edu.cn/a.htm")
    subject = msg["Subject"]

    # Subject 内不含任何 \r / \n，后续文本无法伪装成新的邮件头
    assert "\r" not in subject
    assert "\n" not in subject
    assert subject.startswith("【通知】正常标题")
    # 序列化后 Bcc 等只能出现在 Subject 行内部，不能独立成行
    for line in msg.as_string().splitlines():
        assert not line.lower().startswith("bcc:")
        assert not line.lower().startswith("x-evil:")


# ---------------------------------------------------------------------------
# (c) HTML 正文注入防护
# ---------------------------------------------------------------------------

def test_html_body_escapes_script_and_quotes_in_title():
    title = '<script>alert("x")</script>'
    msg = build_email_message(title, "正文", "https://xcjwb.hfut.edu.cn/a.htm")
    body = _html_body(msg)

    assert "<script>" not in body
    assert "<script" not in body
    assert "&lt;script&gt;" in body
    assert "&quot;x&quot;" in body  # 引号被转义，无法逃逸出文本上下文


def test_html_body_escapes_content():
    content = '正文<script>var a = "p&q";</script>'
    msg = build_email_message("标题", content, "https://xcjwb.hfut.edu.cn/a.htm")
    body = _html_body(msg)

    assert "<script>" not in body
    assert "&lt;script&gt;var a = &quot;p&amp;q&quot;;&lt;/script&gt;" in body


# ---------------------------------------------------------------------------
# (d) 链接 scheme 白名单
# ---------------------------------------------------------------------------

def test_is_safe_http_url_accepts_only_http_https():
    assert is_safe_http_url("https://example.com/a.htm") is True
    assert is_safe_http_url("http://example.com/a.htm") is True
    assert is_safe_http_url("javascript:alert(1)") is False
    assert is_safe_http_url("ftp://example.com/f") is False
    assert is_safe_http_url("data:text/html,<script>") is False
    assert is_safe_http_url("") is False
    assert is_safe_http_url(None) is False
    assert is_safe_http_url("http://") is False  # 缺少主机名


def test_email_body_drops_anchor_for_unsafe_link():
    msg = build_email_message("标题", "正文", 'javascript:alert("x")')
    body = _html_body(msg)

    # 不生成 <a href>，降级为纯文本
    assert "<a href=" not in body
    assert 'javascript:alert(&quot;x&quot;)' in body


def test_relative_link_with_empty_base_url_skipped_with_one_time_warning(monkeypatch, capsys):
    monkeypatch.setattr(noification, "BASE_URL", "")
    html_doc = ('<html><body><a class="articlelist1_a_title" '
                'href="/714/x.htm">2026年通知</a></body></html>')

    assert parse_and_filter(html_doc) == []
    out = capsys.readouterr().out
    assert "BASE_URL" in out  # 明确提示用户去配置 BASE_URL

    # 一次性告警：第二次解析不再重复提示
    parse_and_filter(html_doc)
    assert "BASE_URL" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 附加：S2 环境变量配置、S5 fail-closed 去重、P4 check_and_notify URL 守卫
# ---------------------------------------------------------------------------

def test_email_config_reads_env_variables(monkeypatch):
    env = {
        "SMTP_SERVER": "smtp.qq.com",
        "SMTP_PORT": "587",
        "SMTP_SENDER": "me@qq.com",
        "SMTP_AUTH_CODE": "secret-code",
        "SMTP_RECIPIENT": "you@qq.com",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    try:
        reloaded = importlib.reload(noification)
        assert reloaded.EMAIL_CONFIG == {
            "smtp_server": "smtp.qq.com",
            "smtp_port": 587,
            "sender": "me@qq.com",
            "auth_code": "secret-code",
            "recipient": "you@qq.com",
        }
    finally:
        for key in env:
            monkeypatch.delenv(key, raising=False)
        importlib.reload(noification)  # 恢复模块默认状态

    assert noification.EMAIL_CONFIG["auth_code"] == ""


def test_check_and_notify_dedup(tmp_path, monkeypatch):
    history = tmp_path / "history.txt"
    history.write_text("https://xcjwb.hfut.edu.cn/old.htm\n", encoding="utf-8")
    monkeypatch.setattr(noification, "HISTORY_FILE", str(history))
    monkeypatch.setattr(noification, "get_notification_content", lambda url: "内容")
    sent = []

    def _fake_send(t, l, c=None):
        sent.append((t, l))
        return True  # 模拟邮件发送成功（只有发送成功才会写历史）

    monkeypatch.setattr(noification, "send_notification", _fake_send)

    link = "https://xcjwb.hfut.edu.cn/new.htm"
    assert check_and_notify("新通知2026", link) is True
    assert sent == [("新通知2026", link)]
    assert link in history.read_text(encoding="utf-8")

    # 同一链接第二次 → 去重，不重复推送
    assert check_and_notify("新通知2026", link) is False
    assert len(sent) == 1


def test_check_and_notify_fail_closed_on_history_read_error(tmp_path, monkeypatch):
    # 用目录冒充历史文件，使 open() 抛出 IOError/OSError
    monkeypatch.setattr(noification, "HISTORY_FILE", str(tmp_path))
    monkeypatch.setattr(noification, "get_notification_content",
                        lambda url: pytest.fail("读取历史失败后不应请求详情页"))
    sent = []
    monkeypatch.setattr(noification, "send_notification",
                        lambda t, l, c=None: sent.append(t))

    # fail-closed：读历史失败 → 本轮跳过，不抓取、不推送
    assert check_and_notify("2026年新通知", "https://xcjwb.hfut.edu.cn/new.htm") is False
    assert sent == []


def test_check_and_notify_skips_invalid_url_without_write(tmp_path, monkeypatch):
    history = tmp_path / "history.txt"
    monkeypatch.setattr(noification, "HISTORY_FILE", str(history))
    monkeypatch.setattr(noification, "get_notification_content",
                        lambda url: pytest.fail("非法链接不应请求详情页"))
    sent = []
    monkeypatch.setattr(noification, "send_notification",
                        lambda t, l, c=None: sent.append(t))

    assert check_and_notify("2026年通知", "javascript:alert(1)") is False
    assert sent == []
    assert not history.exists()  # 非法链接不作为去重键写入


def test_send_email_skips_when_unconfigured(capsys):
    # autouse fixture 已把 sender 置空 → 提前返回，绝不建立 SMTP 连接
    send_email("标题", "内容", "https://example.com/a.htm")
    assert "跳过邮件发送" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# P1：SMTP 连接复用 + 单轮发送上限（发送成功才写历史）
# ---------------------------------------------------------------------------

def _configured_email(monkeypatch, port=465):
    """把 EMAIL_CONFIG 置为已配置状态（SMTP 连接本身由 mock 顶替，不联网）。"""
    monkeypatch.setattr(noification, "EMAIL_CONFIG", {
        "smtp_server": "smtp.qq.com",
        "smtp_port": port,
        "sender": "me@qq.com",
        "auth_code": "secret-code",
        "recipient": "you@qq.com",
    })


def _history_and_content(tmp_path, monkeypatch):
    """隔离 HISTORY_FILE 到 tmp_path，并把详情页抓取替换为本地桩。"""
    history = tmp_path / "history.txt"
    monkeypatch.setattr(noification, "HISTORY_FILE", str(history))
    monkeypatch.setattr(noification, "get_notification_content", lambda url: "内容")
    return history


def test_round_reuses_one_smtp_connection_and_closes_it(tmp_path, monkeypatch):
    """(a) 同一轮 3 条通知只建立 1 条 SMTP 连接，复用发送，轮末关闭。"""
    _configured_email(monkeypatch)
    history = _history_and_content(tmp_path, monkeypatch)

    with mock.patch("smtplib.SMTP_SSL") as smtp_ssl_cls:
        instance = smtp_ssl_cls.return_value
        noification._begin_round()

        links = [f"https://xcjwb.hfut.edu.cn/2026/reuse{i}.htm" for i in range(3)]
        for i, link in enumerate(links):
            assert check_and_notify(f"2026年复用通知{i}", link) is True

        # 整轮只构造一次连接、登录一次；3 次发送全部复用同一连接
        assert smtp_ssl_cls.call_count == 1
        assert instance.login.call_count == 1
        assert instance.sendmail.call_count == 3

        # 轮末关闭（main() 的 finally 中调用 close_smtp_connection）
        noification.close_smtp_connection()
        assert instance.quit.called

    # 3 条通知全部写入历史
    assert history.read_text(encoding="utf-8").splitlines() == links


def test_main_round_closes_smtp_connection_in_finally(tmp_path, monkeypatch):
    """(a) 走完 main() 的一轮：启动邮件+3条通知共用 1 条连接，轮末 finally 关闭。"""
    _configured_email(monkeypatch)
    _history_and_content(tmp_path, monkeypatch)

    # 列表页夹具：3 条命中关键词的新通知
    round_html = "<html><body>" + "".join(
        f'<a class="articlelist1_a_title" '
        f'href="https://xcjwb.hfut.edu.cn/2026/main{i}.htm">2026年第{i}号通知</a>'
        for i in range(3)
    ) + "</body></html>"
    monkeypatch.setattr(noification, "get_html", lambda url: round_html)

    # main() 是无限循环：让第一次 time.sleep 抛 KeyboardInterrupt 以退出
    def _stop_sleep(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(noification.time, "sleep", _stop_sleep)

    with mock.patch("smtplib.SMTP_SSL") as smtp_ssl_cls:
        instance = smtp_ssl_cls.return_value
        with pytest.raises(KeyboardInterrupt):
            noification.main()

    # 启动邮件 + 3 条通知共 4 次发送，只建立 1 条连接；轮末 finally 关闭
    assert smtp_ssl_cls.call_count == 1
    assert instance.sendmail.call_count == 4
    assert instance.quit.called


def test_send_cap_only_marks_actually_sent_items(tmp_path, monkeypatch, capsys):
    """(b) 上限=2 时 3 条待发只发 2 条：恰好 2 条历史，第 3 条未被标记。"""
    _configured_email(monkeypatch)
    monkeypatch.setattr(noification, "MAX_EMAILS_PER_ROUND", 2)
    history = _history_and_content(tmp_path, monkeypatch)

    links = [f"https://xcjwb.hfut.edu.cn/2026/cap{i}.htm" for i in range(3)]
    with mock.patch("smtplib.SMTP_SSL") as smtp_ssl_cls:
        instance = smtp_ssl_cls.return_value
        noification._begin_round()

        assert check_and_notify("2026年上限通知0", links[0]) is True
        assert check_and_notify("2026年上限通知1", links[1]) is True
        # 第 3 条被上限截断：不发送、不写历史，下轮自动重试
        assert check_and_notify("2026年上限通知2", links[2]) is False

        assert smtp_ssl_cls.call_count == 1      # 2 次发送仍复用一条连接
        assert instance.sendmail.call_count == 2

    # 恰好 2 条历史记录；截断的第 3 条没有被标记为已推送
    written = history.read_text(encoding="utf-8").splitlines()
    assert written == [links[0], links[1]]
    assert links[2] not in written
    # 截断时有清晰的日志提示
    assert "已达单轮发送上限" in capsys.readouterr().out


def test_dead_cached_connection_triggers_reconnect(tmp_path, monkeypatch):
    """(c) 缓存连接失效（noop() 抛异常）→ 重建连接，发送仍然成功。"""
    _configured_email(monkeypatch)
    _history_and_content(tmp_path, monkeypatch)

    dead = mock.MagicMock(name="dead_connection")
    dead.noop.side_effect = Exception("connection dead")
    monkeypatch.setattr(noification, "_smtp_connection", dead)

    with mock.patch("smtplib.SMTP_SSL") as smtp_ssl_cls:
        instance = smtp_ssl_cls.return_value
        noification._begin_round()

        assert check_and_notify("2026年重连通知", "https://xcjwb.hfut.edu.cn/dead.htm") is True

    # 探活失败 → 丢弃死连接并新建（构造函数被调用 1 次），发送走新连接
    assert smtp_ssl_cls.call_count == 1
    dead.sendmail.assert_not_called()
    assert instance.sendmail.call_count == 1
    assert noification._smtp_connection is instance


def test_failed_send_not_marked_in_history(tmp_path, monkeypatch, capsys):
    """发送失败（sendmail 抛异常）→ 返回 False、不写历史、丢弃缓存连接。"""
    _configured_email(monkeypatch)
    history = _history_and_content(tmp_path, monkeypatch)

    with mock.patch("smtplib.SMTP_SSL") as smtp_ssl_cls:
        instance = smtp_ssl_cls.return_value
        instance.sendmail.side_effect = Exception("SMTP temporary failure")
        noification._begin_round()

        assert check_and_notify("2026年失败通知", "https://xcjwb.hfut.edu.cn/fail.htm") is False

    # 未标记为已推送（历史为空），下轮重试；坏连接被丢弃
    assert history.read_text(encoding="utf-8") == ""
    assert "邮件发送失败" in capsys.readouterr().out
    assert noification._smtp_connection is None


def test_both_connection_branches_keep_verified_tls_context(monkeypatch):
    """连接复用重构后，两个端口分支仍传入校验证书的 SSL 上下文（上一提交的 S1 修复）。"""
    # 465 分支：SMTP_SSL 必须带 context
    _configured_email(monkeypatch, port=465)
    with mock.patch("smtplib.SMTP_SSL") as ssl_cls:
        assert send_email("标题", "内容", "https://example.com/a.htm") is True
        assert ssl_cls.call_args.kwargs["context"].verify_mode == ssl.CERT_REQUIRED

    noification.close_smtp_connection()  # 丢弃 465 缓存连接，避免影响下一分支

    # 587 分支：先连接再 STARTTLS(context=...)
    _configured_email(monkeypatch, port=587)
    with mock.patch("smtplib.SMTP") as smtp_cls:
        instance = smtp_cls.return_value
        assert send_email("标题", "内容", "https://example.com/a.htm") is True
        assert smtp_cls.call_args.kwargs["timeout"] == 10
        instance.starttls.assert_called_once()
        assert instance.starttls.call_args.kwargs["context"].verify_mode == ssl.CERT_REQUIRED
