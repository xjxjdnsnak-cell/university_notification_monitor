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
import types
from unittest import mock

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import noification
from noification import (
    build_email_message,
    check_and_notify,
    fetch_list_page,
    get_html,
    is_safe_http_url,
    parse_and_filter,
    sanitize_header_value,
    send_email,
    send_notification,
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

# 取自真实抓取页面（univ-e2e/page_run0.html，HFUT/博达 CMS 列表页）的代表性片段：
# 条目锚点不带任何 class，位于 <table class="wp_article_list_table"> 内；
# 标题同时出现在 title 属性与锚点文本中（后者可能被截断为省略号）。
REAL_PAGE_LIST_HTML = """
<html><body>
<table width="100%" border="0" cellspacing="0" cellpadding="0" class="wp_article_list_table">
<tr>
<td>
    <table border="0" cellspacing="0" cellpadding="0" width="80%">
        <tbody>
            <tr>
                <td height="28" valign="center" width="20" align="middle"></td>
                <td align="left">
                    <a href='/a4/05/c714a41989/page.htm' target='_blank' title='关于宣城校区2026级新生实行体育课分项选课的通知'>关于宣城校区2026级新生实行体育课分项选课的通知</a>
                </td>
                <td align="right">
                    2026-09-01
                </td>
            </tr>
        </tbody>
    </table>
</td>
</tr>
<tr>
<td>
    <table border="0" cellspacing="0" cellpadding="0" width="80%">
        <tbody>
            <tr>
                <td height="28" valign="center" width="20" align="middle"></td>
                <td align="left">
                    <a href='https://jwc.hfut.edu.cn/info/1250/5925.htm' target='_blank' title='关于本科生自助打印成绩单通识教育选修课成绩展示规则调整的补充通知'>关于本科生自助打印成绩单通识教育选修课成绩展示规则调整的补充...</a>
                </td>
                <td align="right">
                    2026-07-27
                </td>
            </tr>
        </tbody>
    </table>
</td>
</tr>
<tr>
<td>
    <table border="0" cellspacing="0" cellpadding="0" width="80%">
        <tbody>
            <tr>
                <td height="28" valign="center" width="20" align="middle"></td>
                <td align="left">
                    <a href='https://jwc.hfut.edu.cn/info/1249/5869.htm' target='_blank' title='关于开展2025级本科生转专业（第一次）工作的通知'>关于开展2025级本科生转专业（第一次）工作的通知</a>
                </td>
                <td align="right">
                    2026-07-10
                </td>
            </tr>
        </tbody>
    </table>
</td>
</tr>
</table>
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
    monkeypatch.setattr(noification, "_zero_match_warning_shown", False)
    monkeypatch.setattr(noification, "_no_validator_warning_shown", False)
    # 复位 SMTP 连接复用/单轮发送计数/历史去重缓存状态，保证用例之间互不影响
    monkeypatch.setattr(noification, "_smtp_connection", None)
    monkeypatch.setattr(noification, "_round_sent_count", 0)
    monkeypatch.setattr(noification, "_round_new_count", 0)
    monkeypatch.setattr(noification, "_unconfigured_email_skip_count", 0)
    monkeypatch.setattr(noification, "_history_links", None)
    monkeypatch.setattr(noification, "_history_loaded", False)
    monkeypatch.setattr(noification, "_history_line_count", 0)
    # 邮件总开关默认关闭，行为确定且不依赖宿主机环境
    monkeypatch.setattr(noification, "SMTP_DISABLED", False)
    # plyer 可能已安装：屏蔽桌面弹窗，保证测试全程无弹窗副作用
    try:
        from plyer import notification as _plyer_notification
        monkeypatch.setattr(_plyer_notification, "notify", lambda **kwargs: None)
    except ImportError:
        pass
    yield


def _install_fake_plyer(monkeypatch):
    """注入记录型 plyer 桩（无论环境是否装了 plyer 均可断言弹窗调用）。"""
    calls = []
    notif_mod = types.ModuleType("plyer.notification")
    notif_mod.notify = lambda **kw: calls.append(kw)
    plyer_mod = types.ModuleType("plyer")
    plyer_mod.notification = notif_mod
    monkeypatch.setitem(sys.modules, "plyer", plyer_mod)
    monkeypatch.setitem(sys.modules, "plyer.notification", notif_mod)
    return calls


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
    # autouse fixture 已把 sender 置空 → 提前返回，绝不建立 SMTP 连接；
    # 且必须返回 False（未送达）：通知不能被标记为已推送而永久丢失
    assert send_email("标题", "内容", "https://example.com/a.htm") is False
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
    monkeypatch.setattr(noification, "fetch_list_page", lambda url: (round_html, False))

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


# ---------------------------------------------------------------------------
# P-2：内存去重集合（每轮加载一次）+ 历史文件超限裁剪
# ---------------------------------------------------------------------------

def _stub_content_and_send(monkeypatch, sent=None):
    """把详情页抓取与发送替换为本地桩（发送恒成功），可选记录发送结果。"""
    monkeypatch.setattr(noification, "get_notification_content", lambda url: "内容")

    def _send(t, l, c=None):
        if sent is not None:
            sent.append((t, l))
        return True

    monkeypatch.setattr(noification, "send_notification", _send)


def test_two_rounds_same_items_second_round_sends_nothing(tmp_path, monkeypatch):
    """(a) 两轮相同条目：第一轮全发并正确写历史，第二轮全部去重零发送。"""
    history = tmp_path / "history.txt"
    monkeypatch.setattr(noification, "HISTORY_FILE", str(history))
    sent = []
    _stub_content_and_send(monkeypatch, sent)

    links = [f"https://xcjwb.hfut.edu.cn/2026/round{i}.htm" for i in range(2)]

    # 第一轮：2 条全部发送，历史文件按顺序写入（每行一个链接，格式不变）
    noification._begin_round()
    for i, link in enumerate(links):
        assert check_and_notify(f"2026年通知{i}", link) is True
    assert len(sent) == 2
    assert history.read_text(encoding="utf-8").splitlines() == links

    # 第二轮（相同条目）：历史已加载进内存 set，全部命中，零发送
    noification._begin_round()
    for i, link in enumerate(links):
        assert check_and_notify(f"2026年通知{i}", link) is False
    assert len(sent) == 2  # 没有新增发送
    assert history.read_text(encoding="utf-8").splitlines() == links  # 无重复行


def test_dedup_uses_in_memory_set_within_round(tmp_path, monkeypatch):
    """(a) 去重使用每轮加载一次的内存 set：轮内清空历史文件不影响去重。"""
    history = tmp_path / "history.txt"
    monkeypatch.setattr(noification, "HISTORY_FILE", str(history))
    _stub_content_and_send(monkeypatch)

    link = "https://xcjwb.hfut.edu.cn/2026/mem.htm"
    noification._begin_round()
    assert check_and_notify("2026年内存去重通知", link) is True
    assert link in history.read_text(encoding="utf-8")

    # 轮内历史文件被外部清空：内存 set 仍然命中（证明未逐条重读文件）
    history.write_text("", encoding="utf-8")
    assert check_and_notify("2026年内存去重通知", link) is False
    assert history.read_text(encoding="utf-8") == ""

    # 下一轮重新加载（文件为空）→ 该链接再次视为新通知
    noification._begin_round()
    assert check_and_notify("2026年内存去重通知", link) is True
    assert history.read_text(encoding="utf-8").splitlines() == [link]


def test_history_file_trimmed_after_successful_write_over_cap(tmp_path, monkeypatch, capsys):
    """(a) 超过上限时在成功写入后裁剪为最近 KEEP 行，且只记录一次日志。"""
    monkeypatch.setattr(noification, "HISTORY_MAX_LINES", 10)
    monkeypatch.setattr(noification, "HISTORY_KEEP_LINES", 5)
    history = tmp_path / "history.txt"
    old_links = [f"https://xcjwb.hfut.edu.cn/old{i}.htm" for i in range(10)]
    history.write_text("\n".join(old_links) + "\n", encoding="utf-8")
    monkeypatch.setattr(noification, "HISTORY_FILE", str(history))
    _stub_content_and_send(monkeypatch)

    new_link = "https://xcjwb.hfut.edu.cn/new.htm"
    noification._begin_round()
    assert check_and_notify("2026年裁剪通知", new_link) is True

    # 追加后 11 行 > 10 → 裁剪为最近 5 行（新链接保留在最末）
    lines = history.read_text(encoding="utf-8").splitlines()
    assert lines == old_links[6:] + [new_link]
    out = capsys.readouterr().out
    assert "裁剪" in out
    assert out.count("已超过") == 1  # 每次触发只记录一次日志


# ---------------------------------------------------------------------------
# P-3：编码检测（Content-Type charset → apparent_encoding → utf-8）
# ---------------------------------------------------------------------------

class _FakeResponse:
    """模拟 requests.Response：text 按被设置的 encoding 解码 content。"""

    def __init__(self, content, headers=None, apparent_encoding=None,
                 status_code=200):
        self.content = content
        self.headers = headers or {}
        self.apparent_encoding = apparent_encoding
        self.status_code = status_code
        self.encoding = None

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"{self.status_code} HTTP error")

    @property
    def text(self):
        return self.content.decode(self.encoding, errors="replace")


def test_get_html_prefers_content_type_charset_gbk_page(monkeypatch):
    """(b) GBK 声明页面：按 Content-Type 的 charset 正确解码。"""
    text = "关于2026年国庆节放假安排的通知"
    fake = _FakeResponse(text.encode("gbk"),
                         headers={"Content-Type": "text/html; charset=GBK"})
    monkeypatch.setattr(noification.requests, "get",
                        lambda url, headers=None, timeout=None: fake)
    assert get_html("http://example.com/list.htm") == text


def test_get_html_detects_gbk_via_apparent_encoding(monkeypatch):
    """(b) 无 charset 声明的 GBK 页面：apparent_encoding 内容探测解码。"""
    text = "关于2026年竞赛报名的通知"
    fake = _FakeResponse(text.encode("gbk"), headers={},
                         apparent_encoding="gbk")
    monkeypatch.setattr(noification.requests, "get",
                        lambda url, headers=None, timeout=None: fake)
    assert get_html("http://example.com/list.htm") == text


def test_get_html_uses_apparent_encoding_for_undeclared_utf8_page(monkeypatch):
    """(b) 无 charset 声明的 UTF-8 页面：apparent_encoding 识别（修复旧启发式乱码）。"""
    text = "生态环境系2025-2026学年评优通知"
    fake = _FakeResponse(text.encode("utf-8"),
                         headers={"Content-Type": "text/html"},
                         apparent_encoding="utf-8")
    monkeypatch.setattr(noification.requests, "get",
                        lambda url, headers=None, timeout=None: fake)
    assert get_html("http://example.com/list.htm") == text


def test_get_html_falls_back_to_utf8_without_any_hints(monkeypatch):
    """(b) 无 charset 且探测失败（apparent_encoding 为 None）时回退 utf-8。"""
    text = "2026年春季学期注册通知"
    fake = _FakeResponse(text.encode("utf-8"), headers={},
                         apparent_encoding=None)
    monkeypatch.setattr(noification.requests, "get",
                        lambda url, headers=None, timeout=None: fake)
    assert get_html("http://example.com/list.htm") == text


# ---------------------------------------------------------------------------
# P-3：条件请求（ETag/Last-Modified sidecar + 304 短路 + sidecar 容错）
# ---------------------------------------------------------------------------

def test_conditional_get_saves_validators_on_200(tmp_path, monkeypatch):
    """(c) 200 响应把 ETag/Last-Modified 写入 sidecar，供下轮条件请求。"""
    monkeypatch.setattr(noification, "HISTORY_FILE", str(tmp_path / "history.txt"))
    fake = _FakeResponse(
        "<html>2026年通知列表</html>".encode("utf-8"),
        headers={
            "Content-Type": "text/html; charset=utf-8",
            "ETag": '"v1"',
            "Last-Modified": "Wed, 02 Sep 2026 08:00:00 GMT",
        },
    )
    monkeypatch.setattr(noification.requests, "get",
                        lambda url, headers=None, timeout=None: fake)

    html, not_modified = fetch_list_page("http://example.com/list.htm")
    assert html == "<html>2026年通知列表</html>"
    assert not_modified is False

    sidecar = (tmp_path / "history.etag").read_text(encoding="utf-8")
    assert 'ETag: "v1"' in sidecar
    assert "Last-Modified: Wed, 02 Sep 2026 08:00:00 GMT" in sidecar


def test_conditional_get_sends_validators_and_short_circuits_on_304(tmp_path, monkeypatch):
    """(c) 携带上轮缓存的验证头发起请求；304 时短路返回、不返回内容。"""
    monkeypatch.setattr(noification, "HISTORY_FILE", str(tmp_path / "history.txt"))
    (tmp_path / "history.etag").write_text(
        'ETag: "abc123"\nLast-Modified: Tue, 01 Sep 2026 00:00:00 GMT\n',
        encoding="utf-8")

    captured = {}
    fake = _FakeResponse(b"", status_code=304)

    def _fake_get(url, headers=None, timeout=None):
        captured["headers"] = headers
        return fake

    monkeypatch.setattr(noification.requests, "get", _fake_get)

    html, not_modified = fetch_list_page("http://example.com/list.htm")
    assert html is None
    assert not_modified is True
    assert captured["headers"]["If-None-Match"] == '"abc123"'
    assert captured["headers"]["If-Modified-Since"] == "Tue, 01 Sep 2026 00:00:00 GMT"


def test_main_round_skips_parsing_and_sending_on_304(tmp_path, monkeypatch, capsys):
    """(c) 整轮视角：304 时既不解析列表页，也不发送任何通知。"""
    monkeypatch.setattr(noification, "HISTORY_FILE", str(tmp_path / "history.txt"))
    fake = _FakeResponse(b"", status_code=304)
    monkeypatch.setattr(noification.requests, "get",
                        lambda url, headers=None, timeout=None: fake)
    monkeypatch.setattr(noification, "parse_and_filter",
                        lambda html: pytest.fail("304 时不应解析列表页"))
    monkeypatch.setattr(noification, "send_notification",
                        lambda t, l, c=None: pytest.fail("304 时不应发送通知"))

    def _stop_sleep(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(noification.time, "sleep", _stop_sleep)

    with pytest.raises(KeyboardInterrupt):
        noification.main()

    assert "304" in capsys.readouterr().out


def test_sidecar_corruption_and_write_failure_do_not_break_fetch(tmp_path, monkeypatch):
    """(c) sidecar 损坏（读取）或不可写（写入）时优雅降级，抓取不受影响。"""
    monkeypatch.setattr(noification, "HISTORY_FILE", str(tmp_path / "history.txt"))
    # 读取路径：sidecar 含非法 UTF-8 字节 → 解析降级为空验证头，抓取正常
    (tmp_path / "history.etag").write_bytes(b"\xff\xfe garbage \x00 bytes")
    text = "2026年通知页面"
    fake = _FakeResponse(text.encode("utf-8"), headers={},
                         apparent_encoding="utf-8")
    monkeypatch.setattr(noification.requests, "get",
                        lambda url, headers=None, timeout=None: fake)
    assert fetch_list_page("http://example.com/list.htm") == (text, False)

    # 写入路径：sidecar 位置被目录占用 → 写入失败仅告警，本轮结果不受影响
    (tmp_path / "history.etag").unlink()
    (tmp_path / "history.etag").mkdir()
    fake2 = _FakeResponse("第二次抓取2026".encode("utf-8"),
                          headers={"ETag": '"v2"'})
    monkeypatch.setattr(noification.requests, "get",
                        lambda url, headers=None, timeout=None: fake2)
    assert fetch_list_page("http://example.com/list.htm") == ("第二次抓取2026", False)


# ---------------------------------------------------------------------------
# E2E 修复：真实页面结构回退选择器（wp_article_list_table，锚点无 class）
# ---------------------------------------------------------------------------

def test_parse_and_filter_real_page_structure_fallback(monkeypatch):
    """真实页面片段（3 条）：回退选择器命中，标题取 title 属性、相对链接补全。"""
    monkeypatch.setattr(noification, "KEYWORDS", ["通知"])

    results = parse_and_filter(REAL_PAGE_LIST_HTML)

    # 第 2 条锚点文本被截断为"……补充..."，必须取 title 属性里的完整标题
    assert [t for t, _ in results] == [
        "关于宣城校区2026级新生实行体育课分项选课的通知",
        "关于本科生自助打印成绩单通识教育选修课成绩展示规则调整的补充通知",
        "关于开展2025级本科生转专业（第一次）工作的通知",
    ]
    # 相对链接用 BASE_URL 补全；绝对链接原样保留
    assert [l for _, l in results] == [
        "https://xcjwb.hfut.edu.cn/a4/05/c714a41989/page.htm",
        "https://jwc.hfut.edu.cn/info/1250/5925.htm",
        "https://jwc.hfut.edu.cn/info/1249/5869.htm",
    ]


def test_parse_and_filter_fallback_skips_non_notice_links(monkeypatch):
    """回退路径过滤 javascript:/mailto: 等明显非通知链接。"""
    html_doc = ('<html><body><table class="wp_article_list_table"><tr><td>'
                '<a href="javascript:void(0);">下一页2026</a>'
                '<a href="mailto:foo@example.com">2026年联系邮箱</a>'
                '<a href="/714/x.htm" title="2026年真实通知">2026年真实通知</a>'
                '</td></tr></table></body></html>')

    assert parse_and_filter(html_doc) == [
        ("2026年真实通知", "https://xcjwb.hfut.edu.cn/714/x.htm")
    ]


def test_parse_and_filter_prefers_legacy_selector_when_both_present():
    """旧版 class 锚点存在时优先使用，不与 wp_article_list_table 混选。"""
    html_doc = ('<html><body>'
                '<a class="articlelist1_a_title" href="/714/legacy.htm">2026旧版选择器通知</a>'
                '<table class="wp_article_list_table"><tr><td>'
                '<a href="/714/wp.htm" title="2026新版表格通知">2026新版表格通知</a>'
                '</td></tr></table>'
                '</body></html>')

    assert parse_and_filter(html_doc) == [
        ("2026旧版选择器通知", "https://xcjwb.hfut.edu.cn/714/legacy.htm")
    ]


# ---------------------------------------------------------------------------
# E2E 修复：零匹配与 BASE_URL 的轮级提示
# ---------------------------------------------------------------------------

def test_zero_match_structure_warning_shown_once_per_run(monkeypatch, capsys):
    """两种选择器都没匹配到任何锚点 → 一次性提示页面结构可能不匹配。"""
    html_doc = "<html><body><p>不是通知列表的页面</p></body></html>"

    assert parse_and_filter(html_doc) == []
    out = capsys.readouterr().out
    assert "列表页解析到 0 条通知" in out
    assert "页面结构可能不匹配" in out
    assert "TARGET_URL" in out

    # 一次性：再次解析不再重复提示
    parse_and_filter(html_doc)
    assert "页面结构可能不匹配" not in capsys.readouterr().out


def test_zero_match_warning_not_shown_when_anchors_matched_but_keywords_filtered(capsys):
    """锚点匹配成功、只是关键词未命中 → 结构没有问题，不提示结构不匹配。"""
    html_doc = ('<html><body><a class="articlelist1_a_title" '
                'href="https://example.com/a.htm">完全无关的标题</a></body></html>')

    assert parse_and_filter(html_doc) == []
    assert "页面结构可能不匹配" not in capsys.readouterr().out


def test_base_url_warning_at_round_level_for_fallback_items(monkeypatch, capsys):
    """回退条目存在相对链接且 BASE_URL 为空 → 轮级一次性提示（而非逐条）。"""
    monkeypatch.setattr(noification, "BASE_URL", "")
    monkeypatch.setattr(noification, "KEYWORDS", ["通知"])
    # 全部为相对链接的回退结构条目
    html_doc = ('<html><body><table class="wp_article_list_table">'
                '<tr><td><a href="/714/r1.htm" title="2026年相对链接通知1">2026年相对链接通知1</a></td></tr>'
                '<tr><td><a href="/714/r2.htm" title="2026年相对链接通知2">2026年相对链接通知2</a></td></tr>'
                '</table></body></html>')

    assert parse_and_filter(html_doc) == []
    out = capsys.readouterr().out
    assert "BASE_URL" in out

    # 一次性：再次解析不再重复提示
    parse_and_filter(html_doc)
    assert "BASE_URL" not in capsys.readouterr().out


def test_base_url_warning_not_shown_when_all_links_absolute(monkeypatch, capsys):
    """条目全部是绝对链接时，BASE_URL 为空不需要告警，条目照常解析。"""
    monkeypatch.setattr(noification, "BASE_URL", "")
    monkeypatch.setattr(noification, "KEYWORDS", ["通知"])
    html_doc = ('<html><body><table class="wp_article_list_table"><tr><td>'
                '<a href="https://jwc.hfut.edu.cn/info/1249/5869.htm" '
                'title="关于开展2025级本科生转专业（第一次）工作的通知">'
                '关于开展2025级本科生转专业（第一次）工作的通知</a>'
                '</td></tr></table></body></html>')

    assert parse_and_filter(html_doc) == [(
        "关于开展2025级本科生转专业（第一次）工作的通知",
        "https://jwc.hfut.edu.cn/info/1249/5869.htm",
    )]
    assert "BASE_URL" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# E2E 修复：站点无验证头时的一次性提示（304 支持静默失效）
# ---------------------------------------------------------------------------

def test_no_validator_warning_shown_once_per_run(tmp_path, monkeypatch, capsys):
    """站点不返回 ETag/Last-Modified → 一次性提示条件请求不可用。"""
    monkeypatch.setattr(noification, "HISTORY_FILE", str(tmp_path / "history.txt"))
    fake = _FakeResponse("<html>2026年通知列表</html>".encode("utf-8"),
                         headers={"Content-Type": "text/html; charset=utf-8"})
    monkeypatch.setattr(noification.requests, "get",
                        lambda url, headers=None, timeout=None: fake)

    fetch_list_page("http://example.com/list.htm")
    out = capsys.readouterr().out
    assert "站点未返回 ETag/Last-Modified，无法使用条件请求，将全量抓取" in out

    # 一次性：第二次抓取不再重复提示
    fetch_list_page("http://example.com/list.htm")
    assert "站点未返回 ETag/Last-Modified" not in capsys.readouterr().out


def test_no_validator_warning_not_shown_when_validators_present(tmp_path, monkeypatch, capsys):
    """站点正常返回验证头时不提示。"""
    monkeypatch.setattr(noification, "HISTORY_FILE", str(tmp_path / "history.txt"))
    fake = _FakeResponse("<html>2026年通知列表</html>".encode("utf-8"),
                         headers={"Content-Type": "text/html; charset=utf-8",
                                  "ETag": '"v1"'})
    monkeypatch.setattr(noification.requests, "get",
                        lambda url, headers=None, timeout=None: fake)

    fetch_list_page("http://example.com/list.htm")
    assert "站点未返回 ETag/Last-Modified" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# E2E 修复：未配置邮箱不再把通知永久标记为已推送
# ---------------------------------------------------------------------------

def test_unconfigured_email_not_marked_sent_and_retried(tmp_path, monkeypatch, capsys):
    """未配置邮箱：check_and_notify 返回 False、不写历史（下轮重试）。"""
    history = tmp_path / "history.txt"
    monkeypatch.setattr(noification, "HISTORY_FILE", str(history))
    monkeypatch.setattr(noification, "get_notification_content", lambda url: "内容")

    noification._begin_round()
    link = "https://xcjwb.hfut.edu.cn/2026/unconf.htm"
    assert check_and_notify("2026年未配置邮箱通知", link) is False

    # 未写入任何历史；本轮计数器记录了这条"仅提醒、未记录"的通知
    assert history.read_text(encoding="utf-8") == ""
    assert noification._round_new_count == 1
    assert noification._unconfigured_email_skip_count == 1
    assert "跳过邮件发送" in capsys.readouterr().out


def test_main_unconfigured_email_round_warning(tmp_path, monkeypatch, capsys):
    """整轮视角：未配置邮箱时轮末一次性提示 N 条仅提醒、未记录。"""
    monkeypatch.setattr(noification, "HISTORY_FILE", str(tmp_path / "history.txt"))
    monkeypatch.setattr(noification, "get_notification_content", lambda url: "内容")

    rows = "".join(
        f'<tr><td><a href="/714/u{i}.htm" title="2026年未配置邮箱通知{i}">'
        f'2026年未配置邮箱通知{i}</a></td></tr>'
        for i in range(3)
    )
    round_html = ('<html><body><table class="wp_article_list_table">'
                  f'{rows}</table></body></html>')
    monkeypatch.setattr(noification, "fetch_list_page", lambda url: (round_html, False))

    def _stop_sleep(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(noification.time, "sleep", _stop_sleep)

    with pytest.raises(KeyboardInterrupt):
        noification.main()

    out = capsys.readouterr().out
    assert "未配置邮箱（SMTP_SENDER 为空），本轮 3 条通知仅桌面提醒、未记录已推送" in out
    assert "本次检查发现 3 条新通知，成功推送 0 条，3 条待下轮重试" in out
    # 未记录任何已推送链接（历史文件为空），下轮自动重试
    assert (tmp_path / "history.txt").read_text(encoding="utf-8") == ""


# ---------------------------------------------------------------------------
# E2E 修复：SMTP_DISABLED 逃生开关 + 弹窗仅在"已交付"时触发
# ---------------------------------------------------------------------------

def test_smtp_disabled_returns_true_without_unconfigured_warning(monkeypatch, capsys):
    """SMTP_DISABLED=1：邮件按设计禁用 → 视为已交付返回 True，不再提示未配置。"""
    monkeypatch.setattr(noification, "SMTP_DISABLED", True)

    assert send_email("标题", "内容", "https://example.com/a.htm") is True
    out = capsys.readouterr().out
    assert "未配置" not in out
    assert "跳过邮件发送" not in out


def test_toast_suppressed_when_email_send_fails(monkeypatch, capsys):
    """邮件发送失败 → 不弹桌面通知，通知留待下轮重试。"""
    _configured_email(monkeypatch)
    calls = _install_fake_plyer(monkeypatch)

    with mock.patch("smtplib.SMTP_SSL") as smtp_ssl_cls:
        smtp_ssl_cls.return_value.sendmail.side_effect = Exception("SMTP down")
        assert send_notification("2026年弹窗抑制通知", "https://example.com/a.htm", "内容") is False

    assert calls == []
    assert "不弹窗" in capsys.readouterr().out


def test_toast_fires_when_email_delivered(monkeypatch):
    """邮件发送成功 → 正常弹桌面通知。"""
    _configured_email(monkeypatch)
    calls = _install_fake_plyer(monkeypatch)

    with mock.patch("smtplib.SMTP_SSL"):
        assert send_notification("2026年弹窗通知", "https://example.com/a.htm", "内容") is True

    assert len(calls) == 1


def test_toast_fires_when_smtp_disabled(monkeypatch, capsys):
    """SMTP_DISABLED=1：邮件按设计禁用 → 视为已交付，桌面弹窗照常触发。"""
    monkeypatch.setattr(noification, "SMTP_DISABLED", True)
    calls = _install_fake_plyer(monkeypatch)

    assert send_notification("2026年禁用邮件弹窗通知", "https://example.com/a.htm", "内容") is True
    assert len(calls) == 1
    assert "未配置" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# E2E 修复：轮次汇总如实反映推送结果
# ---------------------------------------------------------------------------

def _round_html_with_items(prefix, count):
    """构造一轮 wp_article_list_table 结构的列表页 HTML（相对链接条目）。"""
    rows = "".join(
        f'<tr><td><a href="/714/{prefix}{i}.htm" title="2026年汇总通知{i}">'
        f'2026年汇总通知{i}</a></td></tr>'
        for i in range(count)
    )
    return ('<html><body><table class="wp_article_list_table">'
            f'{rows}</table></body></html>')


def _run_one_round(monkeypatch, round_html):
    """驱动 main() 恰好跑完一轮（time.sleep 抛 KeyboardInterrupt）。"""
    monkeypatch.setattr(noification, "fetch_list_page", lambda url: (round_html, False))

    def _stop_sleep(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(noification.time, "sleep", _stop_sleep)
    with pytest.raises(KeyboardInterrupt):
        noification.main()


def test_main_summary_counts_failed_sends_as_pending(tmp_path, monkeypatch, capsys):
    """发送全部失败：不得谎报"无新通知"，须给出 N/M/K 如实汇总。"""
    _configured_email(monkeypatch)
    _history_and_content(tmp_path, monkeypatch)

    with mock.patch("smtplib.SMTP_SSL") as smtp_ssl_cls:
        smtp_ssl_cls.return_value.sendmail.side_effect = Exception("SMTP down")
        _run_one_round(monkeypatch, _round_html_with_items("fail", 2))

    out = capsys.readouterr().out
    assert "本次检查发现 2 条新通知，成功推送 0 条，2 条待下轮重试" in out
    assert "本次检查无新通知" not in out


def test_main_summary_all_pushed(tmp_path, monkeypatch, capsys):
    """全部推送成功：N=2、M=2、K=0。"""
    _configured_email(monkeypatch)
    _history_and_content(tmp_path, monkeypatch)

    with mock.patch("smtplib.SMTP_SSL"):
        _run_one_round(monkeypatch, _round_html_with_items("ok", 2))

    out = capsys.readouterr().out
    assert "本次检查发现 2 条新通知，成功推送 2 条，0 条待下轮重试" in out


def test_main_summary_no_new_when_all_deduped(tmp_path, monkeypatch, capsys):
    """全部去重命中（确无新通知）时才显示"本次检查无新通知"。"""
    _configured_email(monkeypatch)
    history = _history_and_content(tmp_path, monkeypatch)

    # 预置历史：两条链接都已推送过
    links = [f"https://xcjwb.hfut.edu.cn/714/dup{i}.htm" for i in range(2)]
    history.write_text("\n".join(links) + "\n", encoding="utf-8")

    with mock.patch("smtplib.SMTP_SSL"):
        _run_one_round(monkeypatch, _round_html_with_items("dup", 2))

    out = capsys.readouterr().out
    assert "本次检查无新通知" in out
    assert "本次检查发现" not in out


# ---------------------------------------------------------------------------
# E2E 修复：history.txt/.etag 锚定到脚本目录 + HISTORY_FILE 环境变量覆盖
# ---------------------------------------------------------------------------

def test_history_file_defaults_to_script_directory(monkeypatch):
    """默认 HISTORY_FILE 锚定到脚本所在目录（绝对路径），sidecar 同目录。"""
    monkeypatch.delenv("HISTORY_FILE", raising=False)
    try:
        reloaded = importlib.reload(noification)
        script_dir = os.path.dirname(os.path.abspath(reloaded.__file__))
        assert os.path.isabs(reloaded.HISTORY_FILE)
        assert reloaded.HISTORY_FILE == os.path.join(script_dir, "history.txt")
        # .etag sidecar 与 history.txt 同目录同名
        assert reloaded._etag_store_path() == os.path.join(script_dir, "history.etag")
    finally:
        importlib.reload(noification)


def test_history_file_env_override(tmp_path, monkeypatch):
    """环境变量 HISTORY_FILE 覆盖默认路径，sidecar 跟随其目录。"""
    custom = str(tmp_path / "custom_hist.txt")
    monkeypatch.setenv("HISTORY_FILE", custom)
    try:
        reloaded = importlib.reload(noification)
        assert reloaded.HISTORY_FILE == custom
        assert reloaded._etag_store_path() == str(tmp_path / "custom_hist.etag")
    finally:
        monkeypatch.delenv("HISTORY_FILE", raising=False)
        importlib.reload(noification)


# ---------------------------------------------------------------------------
# E2E 修复：KEYWORDS/BASE_URL/CHECK_INTERVAL/MAX_EMAILS_PER_ROUND 可用环境变量覆盖
# ---------------------------------------------------------------------------

def test_monitor_env_overrides_config_constants(monkeypatch):
    """MONITOR_* 环境变量覆盖模块常量；关键词按逗号分隔并去空白。"""
    env = {
        "MONITOR_KEYWORDS": " 竞赛 , 四、六级 ,",
        "MONITOR_BASE_URL": "https://example.edu.cn/",
        "MONITOR_CHECK_INTERVAL": "1800",
        "MONITOR_MAX_EMAILS_PER_ROUND": "3",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    try:
        reloaded = importlib.reload(noification)
        assert reloaded.KEYWORDS == ["竞赛", "四、六级"]
        assert reloaded.BASE_URL == "https://example.edu.cn/"
        assert reloaded.CHECK_INTERVAL == 1800
        assert reloaded.MAX_EMAILS_PER_ROUND == 3
    finally:
        for key in env:
            monkeypatch.delenv(key, raising=False)
        importlib.reload(noification)


def test_monitor_env_unset_or_invalid_falls_back_to_defaults(monkeypatch):
    """未设置/非法取值时回退到模块默认值。"""
    default_keywords = ['2025级', '2025-2026', '生态环境系', '2026', '报名',
                        '四、六级', '赛']
    monkeypatch.setenv("MONITOR_CHECK_INTERVAL", "not-a-number")
    monkeypatch.setenv("MONITOR_MAX_EMAILS_PER_ROUND", "")
    try:
        reloaded = importlib.reload(noification)
        assert reloaded.KEYWORDS == default_keywords
        assert reloaded.BASE_URL == ""
        assert reloaded.CHECK_INTERVAL == 3600
        assert reloaded.MAX_EMAILS_PER_ROUND == 10
    finally:
        monkeypatch.delenv("MONITOR_CHECK_INTERVAL", raising=False)
        monkeypatch.delenv("MONITOR_MAX_EMAILS_PER_ROUND", raising=False)
        importlib.reload(noification)
