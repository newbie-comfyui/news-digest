#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
三日新闻速递 —— 免费中文资讯聚合 + QQ邮箱推送
================================================================
零成本、免维护：依赖仅 requests，运行在 GitHub Actions 免费额度内。
信息源全部为免费公开的中文 RSS / JSON 接口，每条都带中文原站链接与来源名，
并自动生成 120 字以内的中文概要。

四个板块：
  1. 综合热门
  2. 科技 / AI
  3. 游戏
  4. 广州本地（吃喝玩乐 + 文艺演出活动）

发送节奏：每天北京时间 12:00 由 GitHub Actions 触发，脚本内严格判断
          距"基准日"是否满 3 天的整数倍，是才真正发邮件 —— 严格每 3 天一次。
"""

import os
import re
import sys
import ssl
import html
import json
import smtplib
import urllib.parse
from datetime import datetime, timezone, timedelta, date
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.header import Header
from email.utils import parsedate_to_datetime, formatdate

import requests
import xml.etree.ElementTree as ET

# ---------------------------------------------------------------- 全局配置
CST = timezone(timedelta(hours=8))                             # 北京时间
PER_SECTION = int(os.getenv("PER_SECTION", "15"))             # 每个板块条数（建议 10-20）
SUMMARY_LIMIT = int(os.getenv("SUMMARY_LIMIT", "120"))        # 概要字数上限
ANCHOR_DATE = os.getenv("ANCHOR_DATE", "2026-12-18")          # 严格每3天的基准日
TIMEOUT = 20                                                  # 单个源超时（秒）

# 邮件配置（在 GitHub Secrets 里配置）
MAIL_USER = os.getenv("MAIL_USER", "").strip()                 # 发件邮箱
MAIL_PASSWORD = os.getenv("MAIL_PASSWORD", "").strip()         # 邮箱授权码（非登录密码）
MAIL_TO = os.getenv("MAIL_TO", "332685319@qq.com").strip()     # 收件邮箱
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.qq.com").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, application/json, text/xml, */*",
}

# ---------------------------------------------------------------- 信息源定义
# 每条源: (来源名, url, 类型, 额外请求头)
# 类型: rss | toutiao | douban_event | hotapi
SOURCES = {
    "综合热门": [
        ("中国新闻网", "https://www.chinanews.com.cn/rss/scroll-news.xml", "rss", {}),
        ("今日头条热榜", "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc", "toutiao", {}),
        ("联合早报", "https://plink.anyfeeder.com/zaobao/realtime/china", "rss", {}),
    ],
    "科技 / AI": [
        ("IT之家", "https://www.ithome.com/rss/", "rss", {}),
        ("爱范儿", "https://www.ifanr.com/feed", "rss", {}),
        ("少数派", "https://sspai.com/feed", "rss", {}),
        ("Solidot", "https://www.solidot.org/index.rss", "rss", {}),
        ("机器之心", "https://plink.anyfeeder.com/weixin/AI_era", "rss", {}),
    ],
    "游戏": [
        ("机核网", "https://www.gcores.com/rss", "rss", {}),
        ("IGN中国", "https://www.ign.com.cn/rss", "rss", {}),
    ],
    "广州本地·吃喝玩乐与演出": [
        ("豆瓣同城·广州", "https://m.douban.com/rexxar/api/v2/subject_collection/event_hot/items"
         "?os=ios&for_mobile=1&callback=&start=0&count=100&loc_id=118281", "douban_event",
         {"Referer": "https://m.douban.com/app_topic/event_hot"}),
        # 小红书 / 抖音：尽力而为的可选源，抓不到会自动跳过，不影响本板块其它内容
        ("抖音热榜", "https://api-hot.imsyy.top/douyin", "hotapi", {}),
        ("小红书热榜", "https://api-hot.imsyy.top/xiaohongshu", "hotapi", {}),
    ],
}

# ---------------------------------------------------------------- 工具函数
TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"[ \t\r\f\v]+")


def clean_text(raw):
    if not raw:
        return ""
    text = TAG_RE.sub(" ", str(raw))
    text = html.unescape(text)
    text = SPACE_RE.sub(" ", text)
    return re.sub(r"\n+", " ", text).strip()


def brief(raw, maxlen=None):
    """把摘要压成几句话，控制在 maxlen 字以内。"""
    maxlen = maxlen or SUMMARY_LIMIT
    text = clean_text(raw)
    if not text:
        return ""
    sentences = re.split(r"(?<=[。！？!?；;])", text)
    out = ""
    for s in sentences:
        s = s.strip()
        if not s:
            continue
        if len(out) + len(s) > maxlen and out:
            break
        out += s
        if len(out) >= maxlen:
            break
    out = out[:maxlen].rstrip("，,、 ")
    if out and len(text) > len(out):
        out += "…"
    return out


def parse_time(s):
    if not s:
        return 0
    try:
        return parsedate_to_datetime(s).timestamp()
    except Exception:
        pass
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(str(s)[:19], fmt).replace(tzinfo=CST).timestamp()
        except Exception:
            continue
    return 0


def fetch(url, extra_headers=None):
    h = dict(HEADERS)
    if extra_headers:
        h.update(extra_headers)
    r = requests.get(url, headers=h, timeout=TIMEOUT)
    r.raise_for_status()
    return r


# ---------------------------------------------------------------- 各源解析器
def parse_rss(name, url, extra):
    r = fetch(url, extra)
    try:
        root = ET.fromstring(r.content)
    except ET.ParseError:
        root = ET.fromstring(r.text.encode("utf-8"))
    items = []
    for it in root.findall(".//item"):
        title = clean_text(it.findtext("title", ""))
        link = (it.findtext("link", "") or "").strip()
        raw_desc = (it.findtext("description", "") or "")
        raw_desc += it.findtext("{http://purl.org/rss/1.0/modules/content/}encoded", "") or ""
        pub = it.findtext("pubDate", "") or it.findtext("{http://purl.org/dc/elements/1.1/}date", "")
        if not title or not link:
            continue
        summary = brief(raw_desc) or f"{name}报道：{title}。".rstrip()[:SUMMARY_LIMIT]
        items.append({"title": title, "url": link, "summary": summary,
                      "source": name, "ts": parse_time(pub)})
    return items


def parse_toutiao(name, url, extra):
    data = fetch(url, extra).json()
    items = []
    for d in data.get("data", []):
        title = clean_text(d.get("Title", ""))
        if not title:
            continue
        raw = d.get("Url", "") or ""
        m = re.search(r"(https?://www\.toutiao\.com/(?:trending|article)/\d+)", raw)
        link = m.group(1) if m else "https://www.toutiao.com/search/?keyword=" + urllib.parse.quote(title)
        abstract = clean_text(d.get("Abstract", "") or d.get("abstract", ""))
        summary = brief(abstract) if abstract else f"{name}话题：{title}。"
        summary = summary[:SUMMARY_LIMIT]
        items.append({"title": title, "url": link, "summary": summary,
                      "source": name, "ts": 0})
    return items


def parse_douban_event(name, url, extra):
    data = fetch(url, extra).json()
    items = []
    for d in data.get("subject_collection_items", []):
        title = clean_text(d.get("title", ""))
        link = (d.get("url") or "").strip()
        if not title or not link:
            continue
        subtype = clean_text(d.get("subtype", ""))
        date_s = clean_text(d.get("date") or d.get("time_str", ""))
        addr = clean_text(d.get("address") or d.get("info", ""))
        price = clean_text(d.get("price_range", ""))
        segs = []
        if subtype:
            segs.append(f"{subtype}类活动")
        if date_s:
            segs.append(f"将于{date_s}举行")
        if addr:
            segs.append(f"地点在{addr}")
        if price:
            segs.append(f"票价{price}")
        summary = ("，".join(segs) + "。") if segs else title
        summary = brief(summary) or title
        summary = summary[:SUMMARY_LIMIT]
        items.append({"title": title, "url": link, "summary": summary,
                      "source": name, "ts": parse_time(date_s)})
    return items


def parse_hotapi(name, url, extra):
    """尽力而为的热榜聚合接口（抖音/小红书），字段做兼容。失败抛异常由上层跳过。"""
    data = fetch(url, extra).json()
    raw_list = data.get("data", data if isinstance(data, list) else [])
    if isinstance(raw_list, dict):
        raw_list = raw_list.get("list", []) or raw_list.get("items", [])
    items = []
    for d in raw_list:
        if not isinstance(d, dict):
            continue
        title = clean_text(d.get("title") or d.get("name") or "")
        link = (d.get("url") or d.get("link") or d.get("href") or "").strip()
        if not title:
            continue
        if not link:
            link = "https://www.douyin.com/search/" + urllib.parse.quote(title) if "抖音" in name \
                   else "https://www.xiaohongshu.com/search_result?keyword=" + urllib.parse.quote(title)
        hot = d.get("hot") or d.get("hotValue") or d.get("heat") or ""
        summary = f"{name}热榜话题：{title}" + (f"，热度{hot}" if hot else "") + "。"
        items.append({"title": title, "url": link, "summary": summary[:SUMMARY_LIMIT],
                      "source": name, "ts": 0})
    return items


PARSERS = {
    "rss": parse_rss,
    "toutiao": parse_toutiao,
    "douban_event": parse_douban_event,
    "hotapi": parse_hotapi,
}


# ---------------------------------------------------------------- 抓取 + 均衡挑选
def collect_section(sources, per_section):
    per_source = []
    for name, url, kind, extra in sources:
        try:
            items = PARSERS[kind](name, url, extra)
            items.sort(key=lambda x: x["ts"], reverse=True)
            print(f"  ✓ {name}: {len(items)} 条")
            per_source.append(items)
        except Exception as e:
            print(f"  ✗ {name}: 跳过（{type(e).__name__}）")
            per_source.append([])

    seen_url, seen_title, picked = set(), set(), []
    max_len = max((len(s) for s in per_source), default=0)
    for i in range(max_len):
        for group in per_source:
            if i >= len(group):
                continue
            it = group[i]
            key_url = re.sub(r"[?#].*$", "", it["url"]).strip("/")
            key_title = re.sub(r"\s+", "", it["title"])
            if key_url in seen_url or key_title in seen_title:
                continue
            seen_url.add(key_url)
            seen_title.add(key_title)
            picked.append(it)
            if len(picked) >= per_section:
                return picked
    return picked


# ---------------------------------------------------------------- 渲染
def render_html(sections, now):
    """渲染成 HTML 邮件正文。"""
    esc = html.escape
    parts = [
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\','
        '\'PingFang SC\',\'Microsoft YaHei\',sans-serif;max-width:760px;margin:0 auto;'
        'color:#222;line-height:1.7;">',
        f'<h2 style="border-bottom:2px solid #e74c3c;padding-bottom:8px;">'
        f'📰 三日新闻速递</h2>',
        f'<p style="color:#888;font-size:13px;">{now:%Y-%m-%d %H:%M} · 每个板块 {PER_SECTION} 条 · '
        f'概要均在 {SUMMARY_LIMIT} 字以内</p>',
    ]
    for idx, (name, items) in enumerate(sections, 1):
        parts.append(f'<h3 style="color:#2c3e50;margin-top:26px;">{idx}. {esc(name)}（{len(items)}条）</h3>')
        if not items:
            parts.append('<p style="color:#999;">本期暂无更新</p>')
            continue
        parts.append('<ol style="padding-left:22px;">')
        for it in items:
            parts.append(
                '<li style="margin-bottom:12px;">'
                f'<a href="{esc(it["url"], quote=True)}" style="color:#1a0dab;'
                f'text-decoration:none;font-weight:600;">{esc(it["title"])}</a>'
                f'<div style="color:#555;font-size:14px;margin-top:3px;">{esc(it.get("summary", ""))}</div>'
                f'<div style="color:#999;font-size:12px;margin-top:2px;">来源：{esc(it["source"])}</div>'
                '</li>'
            )
        parts.append('</ol>')
    parts.append(
        '<p style="color:#aaa;font-size:12px;border-top:1px solid #eee;margin-top:28px;'
        'padding-top:12px;">全部信息源为免费公开中文站点，点击标题查看原文。</p>'
    )
    parts.append('</div>')
    return "".join(parts)


def render_text(sections, now):
    """纯文本版本（用于 dry-run 预览）。"""
    lines = [f"📰 三日新闻速递（{now:%Y-%m-%d %H:%M}）", ""]
    for idx, (name, items) in enumerate(sections, 1):
        lines.append(f"【{idx}. {name}】{len(items)}条")
        if not items:
            lines.append("  本期暂无更新")
            lines.append("")
            continue
        for i, it in enumerate(items, 1):
            lines.append(f"{i}. {it['title']}")
            lines.append(f"   {it.get('summary', '')}")
            lines.append(f"   来源：{it['source']} | {it['url']}")
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- 邮件发送
def send_mail(subject, html_body, text_body):
    if not MAIL_USER or not MAIL_PASSWORD:
        print("未配置 MAIL_USER / MAIL_PASSWORD，跳过发送（dry-run）。")
        return None
    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = MAIL_USER
    msg["To"] = MAIL_TO
    msg["Date"] = formatdate(localtime=True)
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    context = ssl.create_default_context()
    if SMTP_PORT == 465:
        server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30, context=context)
    else:
        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30)
        server.starttls(context=context)
    with server:
        server.login(MAIL_USER, MAIL_PASSWORD)
        server.sendmail(MAIL_USER, [MAIL_TO], msg.as_string())
    return True


# ---------------------------------------------------------------- 严格3天判断
def is_due(now):
    anchor = datetime.strptime(ANCHOR_DATE, "%Y-%m-%d").replace(tzinfo=CST)
    delta = (now.date() - anchor.date()).days
    if delta < 0:
        return False, delta
    return (delta % 3 == 0), delta


# ---------------------------------------------------------------- 主流程
def main():
    now = datetime.now(CST)
    due, delta = is_due(now)
    print(f"[{now:%Y-%m-%d %H:%M:%S}] 基准日 {ANCHOR_DATE}，第 {delta} 天，"
          f"{'今日发送' if due else '今日不发送（未满3天）'}")

    # 本地强制运行：FORCE_RUN=1 时忽略3天判断，方便测试
    force = os.getenv("FORCE_RUN", "0") == "1"
    if not due and not force:
        print("未到发送日，退出。")
        return 0

    print(f"开始抓取，每板块 {PER_SECTION} 条，概要≤{SUMMARY_LIMIT}字")
    sections = []
    for name, srcs in SOURCES.items():
        picked = collect_section(srcs, PER_SECTION)
        sections.append((name, picked))

    total = sum(len(x) for _, x in sections)
    print(f"共 {total} 条")

    html_body = render_html(sections, now)
    text_body = render_text(sections, now)

    # 本地预览
    try:
        with open("/workspace/news-digest/preview.html", "w", encoding="utf-8") as f:
            f.write("<!DOCTYPE html><html><head><meta charset='utf-8'></head><body>"
                    + html_body + "</body></html>")
        with open("/workspace/news-digest/preview.txt", "w", encoding="utf-8") as f:
            f.write(text_body)
        print("预览已写入 preview.html / preview.txt")
    except Exception as e:
        print(f"预览写入失败: {e}")

    subject = f"📰 三日新闻速递 {now:%Y-%m-%d}（{total}条）"
    sent = send_mail(subject, html_body, text_body)

    if sent is None:
        print("\n===== 邮件正文预览（dry-run）=====\n")
        print(text_body)
        return 0
    print(f"邮件已发送至 {MAIL_TO}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
