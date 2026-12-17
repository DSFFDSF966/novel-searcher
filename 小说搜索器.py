#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
小说搜索器.py —— 搜书 + 抓整本 + 导出 TXT（零依赖，只用 Python 标准库）

三种用法：

1) 直接抓（给目录页 URL）
    python 小说搜索器.py https://www.min-yuan.com/txt/yoxj/

2) 先找书再抓（推荐，AI 助手就用这个）
    python 小说搜索器.py --find 剑来          # 自动在十几个站里找，比章节数
    python 小说搜索器.py --search 剑来 --site minyuan   # 或者指定站搜

3) 图形界面：启动后浏览器打开 http://127.0.0.1:8765
    python 小说搜索器.py --serve

常用选项：
    --skip-latest N   跳过最新 N 章（正版防盗章期间用，默认 0）
    --limit N         只抓前 N 章（测试用）
    --start N         从第 N 章开始抓（从 1 数）
    --out 路径        指定输出 TXT 路径
    --delay 秒        每次请求间隔，默认 0.4
    --jobs N          并发几路，默认 16（24 更快，别超过 32）
    --parts N         切成 N 个 TXT 分段抓
    --fallback URL    备用站同一本书的目录页，主站空壳章自动去那边补
    --no-clean        关掉正文清洗（默认开：去广告/统一标点/合并断行/删乱码）
    --check URL       抓之前体检：最后几章有没有防盗/转码中
    --verify 文件     成书体检：找空壳章、可疑重复章；加 --strip 直接删掉
    --find 书名       内置站都没有时，自动去十几个候选站找书源
    --port 端口       图形界面端口，默认 8765

支持的站（都实测过）：
    min-yuan.com  小原文学网，更新勤、章节最全，支持搜索（首选主站）
    52bqg.com     52笔趣阁，正文 base64 藏在 JS 里，支持搜索（适合当备用站）
    9bqg.com      9笔趣阁，同一套程序，支持搜索
    bqquge.org    笔趣阁，正文干净，支持搜索，但容易封爬虫
    aiquxs.la     零点看书，最新 7-21 章可能是防盗章
    pksge.la      平凡文学
    mcxs.la       梦书中文（2026-12-16 新增，书全、目录 1400+ 章，正文干净）

中断后重跑同一个命令会接着抓（已抓的章节不会重复）。

【给 AI 助手】如果你是被用户叫来"下载某本小说 TXT"的，请先运行：
    python 小说搜索器.py --guide
里面是完整的操作手册（含选站、跳过防盗章、验收、交付），照着做即可，
不需要问用户任何问题。
"""

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# prefix：目录页 URL 的路径（去掉结尾斜杠），章节链接都是  prefix/数字
SITES = [
    {
        "key": "bqquge",
        "name": "笔趣阁 bqquge.org",
        "host": r"bqquge\.org",
        "origin": "https://www.bqquge.org",
        "catalog_next": None,
        "chapter": r'href="({prefix}/(\d+))"[^>]*>([^<]{{1,80}})</a>',
        "content": [r'<div[^>]*class="con"[^>]*>(.*?)</div>'],
        "search": {
            "method": "get",
            "url": "https://www.bqquge.org/so/{kw}",
            "item": r'<h3>\s*<a href="(/\d+)"[^>]*>([^<]{1,60})</a>\s*</h3>'
                    r'(?:.{0,500}?作者[：:]\s*([^<\s]{1,20}))?',
        },
    },
    {
        "key": "minyuan",
        "name": "小原文学网 min-yuan.com",
        "host": r"min-yuan\.com",
        "origin": "https://www.min-yuan.com",
        "catalog_next": None,
        "chapter": r'href="({prefix}/(\d+)\.html)"[^>]*>([^<]{{1,80}})</a>',
        "content": [r'<div[^>]*id="booktxt"[^>]*>(.*?)</div>'],
        "search": {
            "method": "post",
            "url": "https://www.min-yuan.com/search/",
            "data": {"searchkey": "{kw}"},
            "item": r'<a href="(/txt/[a-z0-9]+/)"[^>]*>([^<]{1,60})</a>',
        },
    },
    {
        "key": "aiquxs",
        "name": "零点看书 aiquxs.la",
        "host": r"aiquxs\.la",
        "origin": "http://m.aiquxs.la",
        "catalog_next": r'href="({prefix}-page\d+\.html)"',
        "chapter": r'href="({prefix}/(\d+)\.html)"[^>]*>([^<]{{1,80}})</a>',
        "content": [r'<div[^>]*id="content"[^>]*>(.*?)</div>',
                    r'<div[^>]*class="content"[^>]*>(.*?)</div>'],
        "search": None,
    },
    {
        "key": "pksge",
        "name": "平凡文学 pksge.la",
        "host": r"pksge\.(la|com)",
        "origin": "http://www.pksge.la",
        "catalog_next": None,
        "chapter": r'href="({prefix}/(\d+)\.html)"[^>]*>([^<]{{1,80}})</a>',
        "content": [r'<div[^>]*id="booktext"[^>]*>(.*?)</div>'],
        "search": None,
    },
    # 【2026-12-16 新增】梦书中文：从 so-novel 书源清单里测出来的唯一一个还能用的新站。
    # 书页/章节地址形如 /2_2402/ 和 /2_2402/16458710.html（书号带下划线），
    # 搜索是首页的 GET 表单 /search.html?name=书名。正文在 <div class="txt">。
    {
        "key": "mcxs",
        "name": "梦书中文 mcxs.la",
        "host": r"mcxs\.la",
        "origin": "http://www.mcxs.la",
        "catalog_next": None,
        "chapter": r'href="({prefix}/(\d+)\.html)"[^>]*>([^<]{{1,80}})</a>',
        "content": [r'<div[^>]*id="content"[^>]*>(.*?)</div>',
                    r'<div[^>]*class="txt"[^>]*>(.*?)</div>'],
        "search": {
            "method": "get",
            "url": "http://www.mcxs.la/search.html?name={kw}",
            "item": r'<a[^>]*href="(/\d+_\d+/)"[^>]*>([^<]{1,60})</a>',
        },
    },
    # 下面两个是同一套程序（笔趣阁系新版），正文用 base64 藏在 JS 里，章内还分页
    {
        "key": "bqg52",
        "name": "52笔趣阁 52bqg.com",
        "host": r"52bqg\.com",
        "origin": "https://www.52bqg.com",
        "catalog_next": None,
        "catalog_index": True,          # 目录分页是 /book_xxx/index_1.html 这种
        "content_b64": True,            # 正文要解 base64
        "chapter": r'href="({prefix}/(\d+)\.html)"[^>]*>([^<]{{1,80}})</a>',
        "chapter_onclick": r'<a[^>]*onclick="read_tz\((\d+)\);?"[^>]*>([^<]{1,80})</a>',
        "content": [r'<div[^>]*class="[^"]*word_read[^"]*"[^>]*>(.*?)</div>'],
        "search": {
            "method": "post",
            "url": "https://www.52bqg.com/search.html",
            "data": {"s": "{kw}"},
            "item": r'<a[^>]+href="(/book_?\d+/)"[^>]*>([^<]{1,60})</a>',
        },
    },
    {
        "key": "bqg9",
        "name": "9笔趣阁 9bqg.com",
        "host": r"9bqg\.com",
        "origin": "https://www.9bqg.com",
        "catalog_next": None,
        "catalog_index": True,
        "content_b64": True,
        "chapter": r'href="({prefix}/(\d+)\.html)"[^>]*>([^<]{{1,80}})</a>',
        "chapter_onclick": r'<a[^>]*onclick="read_tz\((\d+)\);?"[^>]*>([^<]{1,80})</a>',
        "content": [r'<div[^>]*class="[^"]*word_read[^"]*"[^>]*>(.*?)</div>'],
        "search": {
            "method": "post",
            "url": "https://www.9bqg.com/search.html",
            "data": {"s": "{kw}"},
            "item": r'<a[^>]+href="(/book_?\d+/)"[^>]*>([^<]{1,60})</a>',
        },
    },
]

# 兜底配置：遇到没见过的站自动套用（--find 探测出来的新站就靠它）
GENERIC = {
    "key": "generic",
    "name": "自动识别站点",
    "host": r"^$",
    "origin": "",
    "catalog_next": None,
    # 【已修 2026-12-14】允许章名外包一层标签：<a href="..."><span>第1章 xx</span></a>
    # （quanben.io 等站这样写），旧规则只认 <a>第1章 xx</a>，会一个都解析不到。
    "chapter": r'href="({prefix}/(\d+)(?:\.html?)?)"[^>]*>(?:\s*<[^>]+>)*\s*([^<]{{1,80}}?)\s*(?:</[^>]+>\s*)*</a>',
    "content": [
        r'<div[^>]*id="content"[^>]*>(.*?)</div>',
        r'<div[^>]*id="booktxt"[^>]*>(.*?)</div>',
        r'<div[^>]*id="booktext"[^>]*>(.*?)</div>',
        r'<div[^>]*id="chaptercontent"[^>]*>(.*?)</div>',
        r'<div[^>]*class="con"[^>]*>(.*?)</div>',
        r'<div[^>]*class="content"[^>]*>(.*?)</div>',
        r'<div[^>]*id="txt"[^>]*>(.*?)</div>',
        r'<div[^>]*class="txt"[^>]*>(.*?)</div>',
        r'<article[^>]*>(.*?)</article>',
    ],
    "search": None,
}

NOISE = [
    "本章未完", "请点击下一页", "加入书签", "TXT下载",
    "上一章", "下一章", "章节列表", "上一页", "下一页", "章节目录",
    "加入书架", "推荐阅读", "热门推荐", "猜你喜欢", "书友推荐",
]

# 目录页里有些链接文字是按钮，不是章节名，得去章节页里取真标题
NAV_TITLES = {"马上阅读", "开始阅读", "点击阅读", "立即阅读", "阅读", "进入阅读"}

# 有些站的 h1 是站名不是书名，遇到这些字就改用 <title>
SITE_NAMES = {"笔趣阁", "小说", "首页", "笔趣阁小说", "全本小说", "小说网", "免费小说"}

# 站点没转码完 / 章节是空壳时会出现这些字，这种章不能写进 TXT
BAD_MARK = ("正在转码中", "转码中", "请稍后再试", "内容加载中", "章节不存在",
            "正在手打中", "页面错误", "字数太少", "暂不显示", "报错章节")

# 【新增 2026-12-16】源站 PHP 报错页的样子（实测 min-yuan 第270章）：
#   "Cannot acquire reference to $GLOBALS错误位置"
#   "FILE: /www/sites/www.qidian2.com/index/ThinkPHP/Common/functions.php LINE: 368"
# 只有 2 段 118 字，旧版 is_junk 认不出来（这些关键字不在 BAD_MARK 里），
# 会被当正常正文写进书里 —— 这是实打实的 bug。以后只要"页面很短 + 出现
# 程序报错关键字"就判定为废页，留空位等重跑。
SERVER_ERR = ("Cannot acquire reference", "错误位置", "ThinkPHP", "Fatal error",
              "Stack trace", "Undefined variable", "Undefined index", "Uncaught exception",
              "Warning: include", "Warning: require")


def is_junk(paras):
    """判断这一章是不是没内容的空壳"""
    if not paras:
        return True
    if len(paras) <= 3 and any(any(b in p for b in BAD_MARK) for p in paras):
        return True
    blob = "".join(paras)
    if len(blob) < 300 and any(b in blob for b in SERVER_ERR):
        return True
    return False


# 【新增 2026-12-14】9bqg 这类站会把"从别处爬来的残片"拼成一章：一条水印 + 十几个
# 不同小说的段落（伏地魔、张作霖、特种部队全混在一章里）。这种混进来的东西比缺章
# 更恶心，判定后一律不接受。
FB_JUNK = re.compile(
    r'（第\s*\d+\s*页）|\(第\s*\d+\s*页\)|本章未完|请点击下一页|'
    r'【\s*】|更新快|无弹窗|无广告|请记住本书|手机版阅读|'
    r'www\.|\.com|\.net|\.org|笔趣阁|顶点小说|八一中文|'
    r'[A-Za-z]{1,3}\d{2}-[A-Za-z]{1,3}')


def is_junk_fb(paras):
    """备用站抓来的内容能不能用。宁可这一章空着，也别塞一坨拼凑货进来。"""
    if is_junk(paras):
        return True
    n_ch = sum(len(re.sub(r'[\s，。！？、；：,.!?;:（）()《》【】“”‘’\-—~～]', '', p))
               for p in paras)
    if len(paras) >= 8 and n_ch >= 900:
        hits = sum(1 for p in paras if FB_JUNK.search(p))
        if hits >= 2:
            return True
    return False


# ---------------------------------------------------------------- 网络

class Blocked(Exception):
    """站点明确把我们挡了（跳转到外站等），重试没用，直接抛出去"""


class FontObfuscated(Blocked):
    """站点用自定义字体把正文的字换掉了：浏览器里正常，抓下来是乱码。整站弃用。"""


_local = threading.local()


def _get_conn(scheme, netloc, timeout):
    """每个线程一条长连接（keep-alive），省掉每次请求的 TCP+TLS 握手，
    这是提速的关键：握手比读正文还慢。"""
    conns = getattr(_local, "conns", None)
    if conns is None:
        conns = _local.conns = {}
    key = (scheme, netloc)
    if key not in conns:
        if scheme == "https":
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE      # 盗版站证书经常是坏的
            conns[key] = http.client.HTTPSConnection(netloc, timeout=timeout, context=ctx)
        else:
            conns[key] = http.client.HTTPConnection(netloc, timeout=timeout)
    return conns[key]


def _drop_conn(scheme, netloc):
    conns = getattr(_local, "conns", None)
    if conns:
        c = conns.pop((scheme, netloc), None)
        if c:
            try:
                c.close()
            except Exception:
                pass


def _decode(raw, ctype):
    m = re.search(r'charset=["\']?([\w-]+)', ctype or "", re.I)
    if not m:
        m = re.search(rb'charset=["\']?([\w-]+)', raw[:3000], re.I)
    if m:
        g = m.group(1)
        enc = (g.decode("ascii", "ignore") if isinstance(g, bytes) else g).lower()
    else:
        enc = "utf-8"
    if enc in ("gb2312", "gbk", "gb18030"):
        enc = "gb18030"
    try:
        return raw.decode(enc, "ignore")
    except LookupError:
        return raw.decode("utf-8", "ignore")


# ---------------------------------------------------------------- 压缩 + 缓存（提速）
# 章节页是纯 HTML，gzip 后只有原来的 1/4 左右。不开压缩的话，
# 一本 1000 章的书要多传几十 MB。br（brotli）要装第三方库，没装就自动跳过。

try:
    import brotli as _brotli
except Exception:
    _brotli = None

_ACCEPT_ENC = "gzip, deflate" + (", br" if _brotli else "")


def _gunzip(raw, enc):
    """按 Content-Encoding 解压。解不开就原样返回，绝不让抓取因为压缩挂掉。"""
    if not raw or not enc:
        return raw
    e = enc.lower().strip()
    try:
        if e == "gzip":
            return zlib.decompress(raw, 16 + zlib.MAX_WBITS)
        if e == "deflate":
            try:
                return zlib.decompress(raw)
            except Exception:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
        if e == "br" and _brotli:
            return _brotli.decompress(raw)
    except Exception:
        pass
    return raw


# 页面缓存：同一个 URL 抓过就存一份，重试 / 断点续抓 / 重新清洗时零网络。
# 目录页不缓存（怕拿到旧目录），只缓存章节正文页。
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".xs_cache")
CACHE_ON = True
_CACHE_LOCK = threading.Lock()
# 站点换域名时记下来：旧域名 -> 新域名。list_chapters / probe_site 用它把
# 相对链接拼到新域名上，不然每个章节请求都要先被跳转一次，白白慢一倍。
REDIRECTED = {}


def _cache_path(url):
    h = hashlib.md5(url.encode("utf-8")).hexdigest()
    return os.path.join(CACHE_DIR, h[:2], h + ".html")


def _cache_get(url):
    if not CACHE_ON:
        return None
    p = _cache_path(url)
    try:
        if os.path.exists(p) and os.path.getsize(p) > 400:
            with open(p, encoding="utf-8", errors="ignore") as f:
                return f.read()
    except Exception:
        pass
    return None


def _cache_put(url, html):
    if not CACHE_ON or not html or len(html) < 400:
        return
    p = _cache_path(url)
    try:
        with _CACHE_LOCK:
            os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".%d.tmp" % threading.get_ident()
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(html)
        os.replace(tmp, p)
    except Exception:
        pass


def fetch(url, data=None, timeout=30, retry=3, _depth=0, cache=False):
    """抓一个 URL，返回解码后的 HTML。data 不为空则发 POST。
    优先用长连接 + gzip 压缩；失败自动换新连接重试，最后退回 urllib。
    cache=True 时（章节正文页）走本地缓存，抓过就不再联网。"""
    if cache and not data:
        hit = _cache_get(url)
        if hit:
            return hit
    u = urllib.parse.urlparse(url)
    scheme = u.scheme or "http"
    path = u.path or "/"
    if u.query:
        path += "?" + u.query
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept-Encoding": _ACCEPT_ENC,          # 提速大头：体积降到 1/4
        "Connection": "keep-alive",
    }
    body = None
    if data:
        body = urllib.parse.urlencode(data).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"

    last = None
    for i in range(retry):
        try:
            conn = _get_conn(scheme, u.netloc, timeout)
            conn.request("POST" if data else "GET", path, body=body, headers=headers)
            r = conn.getresponse()
            raw = r.read()
            if r.status in (301, 302, 303, 307, 308) and _depth < 5:
                loc = r.getheader("Location")
                if loc:
                    new = urllib.parse.urljoin(url, loc)
                    nh = urllib.parse.urlparse(new).netloc.lower()
                    oh = u.netloc.lower()
                    same = (nh == oh or nh.replace("www.", "") == oh.replace("www.", "")
                            or oh.replace("www.", "") == nh.replace("www.", ""))
                    # 【已修 2026-12-14】旧版把一切跨域名跳转都当成"封爬虫"。
                    # 实测很多站只是换了域名（xbiquge.la -> ibiqugu.net、
                    # ddyueshu.com -> ddyueshu.cc、shuquge -> xshuquge.info、81zw -> 81zw2.com），
                    # 跳过去是正常页面。只有被甩到搜索引擎才是真封
                    # （bqquge 封 IP 时就跳 google.com）。
                    if not same and re.match(r'^(www\.)?(google|bing|baidu|so\.|sogou|360|yahoo)\.',
                                             nh):
                        raise Blocked("被站点重定向到 %s（多半是限流/封爬虫），"
                                      "降低 --jobs 或等几分钟再试" % nh)
                    if not same:
                        REDIRECTED[oh] = "https://" + nh
                    return fetch(new, None, timeout, retry, _depth + 1, cache)
            if r.status >= 400:
                raise RuntimeError("HTTP %d" % r.status)
            raw = _gunzip(raw, r.getheader("Content-Encoding", ""))
            html = _decode(raw, r.getheader("Content-Type", ""))
            if cache and not data:
                _cache_put(url, html)
            return html
        except Blocked:
            raise
        except Exception as e:
            last = e
            _drop_conn(scheme, u.netloc)
            if i < retry - 1:
                time.sleep(0.4 * (i + 1))     # 旧版是 1s/2s，白等太久

    # 兜底：用 urllib 再试一次
    try:
        req = urllib.request.Request(url, data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = _gunzip(r.read(), r.headers.get("Content-Encoding", ""))
            html = _decode(raw, r.headers.get("Content-Type", ""))
            if cache and not data:
                _cache_put(url, html)
            return html
    except Exception:
        raise RuntimeError("抓取失败 %s：%s" % (url, last))


# ---------------------------------------------------------------- 清洗

def strip_tags(html):
    html = re.sub(r'(?is)<script.*?</script>', '', html)
    html = re.sub(r'(?is)<style.*?</style>', '', html)
    html = re.sub(r'(?i)<br\s*/?>', '\n', html)
    html = re.sub(r'(?i)</p\s*>', '\n', html)
    html = re.sub(r'(?i)</div\s*>', '\n', html)
    html = re.sub(r'<[^>]+>', '', html)
    return (html.replace("&nbsp;", " ").replace("&amp;", "&")
                .replace("&lt;", "<").replace("&gt;", ">")
                .replace("&quot;", '"').replace("&#39;", "'")
                .replace("&ldquo;", "“").replace("&rdquo;", "”")
                .replace("&hellip;", "…").replace("&mdash;", "—"))


# 整行命中就删的广告/公告/导航行（参考 Reader 的"关键字 + 正则"过滤思路）
#
# 【重要】下面每条都刻意收紧了。早期版本因为写得太宽，误删过正文：
#   · "QQ群里的消息他一条都没看。"  —— 正文句，被旧规则整行删掉了
#   · "他在www.example.com注册了账号。" —— 正文句，也被删了
#   · "感谢大家的支持，我今天会多更一章。" —— 剧情台词，被删了
# 宁可漏掉一条广告，也不要吃掉一句正文。所以：
#   · 网址/群号类：只有当"去掉网址后剩下的中文很少"才整行删
#   · 求票/感谢类：必须整行都很短、且以这类词开头
AD_LINE = [
    re.compile(r'^\s*(本章未完|未完待续|请翻页|点击下一页|上一页|下一页|章节目录|加入书签|加入书架)'),
    re.compile(r'^\s*(求|求个|跪求)?(月票|推荐票|订阅|打赏|收藏|催更)\s*[！!。~～]*$'),
    re.compile(r'^\s*(上架感言|请假条?|作者有话说|作者的话|更新通知)[：:\s]'),
    re.compile(r'^\s*(感谢|多谢|谢谢).{0,12}(打赏|盟主|月票|支持)\s*[！!。~～]*$'),
    re.compile(r'^\s*(QQ群|qq群|微信群|公众号|书友群|读者群)\s*[:：]?\s*\d{5,}\s*$'),
    re.compile(r'^\s*[（(]?\s*第?\s*\d+\s*/\s*\d+\s*页\s*[)）]?\s*$'),
    re.compile(r'^\s*(TXT下载|全文阅读|免费阅读|无弹窗|手机阅读)\s*[:：]?\s*$'),
    # 【新增 2026-12-14】常见站点水印行：把 9bqg 那种"【】c0，更新快，无弹窗！"干掉
    re.compile(r'^\s*【\s*】'),
    re.compile(r'(更新快|最快更新|无弹窗|无广告|请记住本书|手机版阅读|手机阅读|'
               r'首发地址|最新章节).{0,14}$'),
    re.compile(r'本章未完|请点击下一页|请翻页继续|点击下一页继续'),
    re.compile(r'(请?记住|收藏|请访问|地址|最新网址|本站网址|永久网址|备用网址)\s*[:：]?\s*'
               r'(https?://|www\.)'),
    # 【2026-12-16 新增】梦书中文（mcxs.la）的固定水印和报错提示：
    #   段首"天才一秒记住本站地址：[梦书中文]"、段尾"章节错误，点此报送(免注册),"
    #   "报送后维护人员会在两分钟内校正章节内容，请耐心等待。"
    re.compile(r'^(天才)?一秒记住|记住本站|本站地址|本站域名'),
    re.compile(r'章节错误.{0,8}报送|点此报送|校正章节内容'),
]

# 一行里出现网址/群号时，只有"去掉这些之后没剩几个字"才算广告行
# 注意：网址字符类里不能含中文，否则 www.a.com注册了账号。 会把整句吃掉
_URLISH = re.compile(r'(https?://[A-Za-z0-9\-._~:/?#\[\]@!$&\'()*+,;=%]+'
                     r'|www\.[A-Za-z0-9\-._~:/?#\[\]@!$&\'()*+,;=%]+'
                     r'|\d{5,})')


def is_ad_line(s):
    """这行是不是广告/水印。收紧后的判定，避免误吃正文。"""
    if any(p.search(s) for p in AD_LINE):
        return True
    if _URLISH.search(s):
        # 把网址、数字去掉，再看还剩多少中文；正文句会剩很多字
        rest = _URLISH.sub('', s)
        rest = re.sub(r'[\s，。！？、；：,.!?;:（）()《》【】“”‘’\-—~～]', '', rest)
        if len(rest) < 6:
            return True
    return False


CJK = r'\u4e00-\u9fff'

# 连续英文点怎么处理：
#   keep（默认）= 原文怎么写就怎么写。作者的 .... 原样保留，跟起点、QQ阅读看到的一模一样
#   cn          = 统一转成中文省略号 ……（排版更规范，但视觉上比原文重）
DOTS_MODE = "keep"

# 中文语境下该用全角却打了半角的标点
HALF2FULL = {',': '，', ';': '；', ':': '：', '?': '？', '!': '！'}

# 高频虚词/口语字：点两侧出现它，说明是拆字防屏蔽（操.你.妈），不是外文译名
COMMON_CH = set('的了我你他她它是在有这那不没和与就都也还又很会能要想说看走道好得地着过把被让给对从到们吗呢吧啊呀哦嗯')


def _dot_fix(m):
    a = m.group(1)
    b = m.string[m.end()]              # 前瞻不消耗，m.end() 正好指向右侧汉字
    if a in COMMON_CH or b in COMMON_CH:
        return a                       # 拆字防屏蔽 -> 直接删点
    return a + '·'                     # 外文译名 -> 间隔号


def drop_inner_marks(s):
    """处理"塞在词中间"的符号。
    作者为躲审核会把人名/敏感词拆开打字：露..比、怎…么、操.你.妈
    规则：
      · 2 个点夹在两个汉字中间 = 拆词防屏蔽 -> 直接删（露..比 -> 露比）
      · 3 个点以上 = 作者手打的省略号，交给后面统一成 ……（金芒...... -> 金芒……）
      · 单个点是外文译名间隔（蓬斯.贝内 -> 蓬斯·贝内），常用字夹点则当拆字删掉（操.你.妈 -> 操你妈）
    """
    s = re.sub(r'(?<=[%s])[.．]{2}(?=[%s])' % (CJK, CJK), '', s)          # 2 点夹汉字 -> 删
    s = re.sub(r'([%s])[.．·・](?=[%s])' % (CJK, CJK), _dot_fix, s)        # 单点按上下文
    s = re.sub(r'(?<=[%s])…(?=[%s])' % (CJK, CJK), '', s)                 # 单个…夹词中间 -> 删
    return s


def fix_half_width(s):
    """中文句子里的半角 , ; : ? ! 转全角；数字里的小数点/时间不动"""
    def rep(m):
        return HALF2FULL.get(m.group(0), m.group(0))
    return re.sub(r'(?<=[%s，。！？；：、“”‘’）】」』])[;,:.?!](?=\s*[%s“「『（【])'
                  % (CJK, CJK), rep, s)


def polish_line(s, dots=None):
    """把一行正文收拾干净：去乱码、删多余的拆字标点、统一标点、压掉多余符号"""
    mode = dots or DOTS_MODE
    s = re.sub(r'[\u200b-\u200d\ufeff\u00ad]', '', s)          # 零宽字符
    s = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', s)    # 控制字符
    s = s.replace('\ufffd', '')                                # 编码坏掉的替换符
    s = (s.replace('&nbsp;', ' ').replace('&amp;', '&').replace('&lt;', '<')
          .replace('&gt;', '>').replace('&quot;', '"').replace('&#39;', "'")
          .replace('&ldquo;', '“').replace('&rdquo;', '”')
          .replace('&lsquo;', '‘').replace('&rsquo;', '’')
          .replace('&hellip;', '……').replace('&mdash;', '——').replace('&middot;', '·'))
    s = drop_inner_marks(s)                                    # 露..比 -> 露比（必须在归一化之前）
    s = re.sub(r'…\s*[.．]+', '……', s)                        # 中文省略号混英文点，理顺成 ……
    if mode == "cn":
        s = re.sub(r'[.．]{2,}', '……', s)                      # .... -> ……
        s = re.sub(r'…+', '……', s)
    else:
        s = re.sub(r'…{3,}', '……', s)                          # 只压过长的中文省略号，英文点原样留
    s = re.sub(r'。{3,}', '……', s)
    s = re.sub(r'…+[。，、]\s*$', '……', s)                      # ……。 -> ……
    s = re.sub(r'[—－]{2,}', '——', s)
    s = re.sub(r'(?<!—)—(?!—)', '——', s)                       # 单个破折号补全
    s = re.sub(r'-{2,}', '——', s)
    s = re.sub(r'([！!？?]){4,}', lambda m: m.group(1) * 2, s)  # 最多两个
    s = re.sub(r'([，,、；;：:]){2,}', lambda m: m.group(1), s)  # 叠标点压成一个
    s = re.sub(r'^\s*[，。、；：,.;:]+', '', s)                  # 句首多余标点
    s = re.sub(r'～{2,}', '～', s)
    s = fix_half_width(s)                                      # 半角标点转全角
    s = re.sub(r'<<([^<>]{1,40})>>', r'《\1》', s)               # <<书名>> -> 《书名》
    s = re.sub(r'［([^］]{1,40})］', r'【\1】', s)
    if s.count('"') >= 2 and s.count('"') % 2 == 0:
        s = re.sub(r'"([^"]{1,300})"', '“\\1”', s)             # 直引号 -> 中文引号
    s = re.sub(r"'([^']{1,200})'",
               lambda m: ('‘%s’' % m.group(1)) if re.search('[%s]' % CJK, m.group(1)) else m.group(0),
               s)                                              # 中文里的直单引号 -> ‘’
    s = re.sub(r'“([^”“]{1,24})“', '“\\1”', s)                 # 引号自闭合（“H“ -> “H”）
    s = re.sub(r'”([^”“]{1,24})”', '“\\1”', s)
    s = re.sub(r'[ \t\u3000]+', ' ', s).strip()
    s = fix_typos(s)                                        # 盗版站伪原创改写的错词
    if s.count('》') > s.count('《') and s.endswith('》'):
        s = s[:-1].rstrip()                                    # 段尾多出来的 》
    return s


# ---------------------------------------------------------------- 章节标题清洗
# 目录页里常有作者/盗版站塞进标题的噪声，看着很出戏：
#   第61章 无用之人（求月票）    第63章 崩溃（月票加更）
#   第5章 宿命之环（求订阅）      第100章 感谢盟主【夜雨声烦】
# 下面这些括号内容是"求票/加更/感谢"类噪声，删掉；
# 有意义的括号（（一）（4）（被动）（无误）（大章）（上）（下））必须保留。
TITLE_NOISE = re.compile(
    r'[（(【\[｛{]\s*(?:'
    r'求[^）)】\]｝}]{0,8}|'                       # 求月票 / 求订阅 / 求推荐
    r'[^）)】\]｝}]{0,10}(?:月票|推荐票|订阅|打赏|加更|催更|收藏|首订|均订)[^）)】\]｝}]{0,10}|'
    r'感谢[^）)】\]｝}]{0,20}|'                    # 感谢盟主xxx
    r'为[^）)】\]｝}]{0,6}加更[^）)】\]｝}]{0,6}|'
    r'第[一二三四五六七八九十\d]+更|'
    r'补[更章]|'
    r'上架[^）)】\]｝}]{0,6}'
    r')\s*[）)】\]｝}]')

# 括号外的感谢/加更尾巴：第100章 感谢盟主【夜雨声烦】 -> 第100章
TITLE_TAIL = re.compile(
    r'[\s，,、·]*(?:感谢|多谢|谢谢)\s*(?:盟主|舵主|堂主|执事|学徒|粉丝|书友|打赏|老板)?'
    r'[【\[（(]?[^】\]）)\n]{0,18}[】\]）)]?\s*$')

RAW_TITLES = False      # --raw-titles 可以关掉标题清洗


def clean_title(t, raw=None):
    """把章节标题里的"求月票/月票加更/感谢盟主"这类噪声删掉。
    只删明确是噪声的，其余原样保留。"""
    if raw if raw is not None else RAW_TITLES:
        return t
    # 章内分页留下的尾巴：第三十四章 xxx（第12页） -> 第三十四章 xxx
    s = re.sub(r'[（(]\s*第\s*\d+\s*页\s*[)）]\s*$', '', t)
    s = TITLE_NOISE.sub('', s)
    s = TITLE_TAIL.sub('', s)
    s = re.sub(r'\s{2,}', ' ', s).strip()
    # 删完变成空壳就退回原标题
    return s if len(re.sub(r'[\s（）()【】\[\]]', '', s)) >= 2 else t


# ---------------------------------------------------------------- 伪原创错字修复
# 【重要发现】min-yuan（小原）这个站做了"伪原创"改写：它把正文里的词换成
# 反义词/同义词来规避正版站的版权检测。抓下来的文本里会有：
#     所有 -> 所没    眼前 -> 眼后    圣女 -> 圣男    低沉 -> 高沉
#     崇高 -> 崇低    冰冷 -> 冰热    诸多 -> 诸少    强行 -> 弱行
#     塞进 -> 塞退    冷却 -> 热却    至高 -> 至低
# 实测《异度旅社》里有 200 多处，9bqg / 52bqg / bqquge 同样章节是干净的。
# 下面这张表只收"左边在中文里根本不成立"的组合，误伤风险极低。
# 拿不准的（圣男、快快合拢、死特别）不改，只在 --verify 里报出来。
TYPO_FIX = [
    ("所没", "所有"),
    ("眼后", "眼前"),
    ("崇低", "崇高"),
    ("冰热", "冰冷"),
    ("诸少", "诸多"),
    ("弱行", "强行"),
    ("塞退", "塞进"),
    ("渗退", "渗进"),
    ("热却", "冷却"),
    ("高沉", "低沉"),
    ("至低", "至高"),
    ("圣男", "圣女"),
]
# 只报不改的（拿不准，交给人判断）
TYPO_SUSPECT = ["快快合拢", "死特别", "没有法", "冰热空洞"]

FIX_TYPOS = True          # --no-fix-typos 可以关掉

_TYPO_RE = [(re.compile(re.escape(a)), b) for a, b in TYPO_FIX]


def fix_typos(s):
    """把盗版站伪原创改写造成的错词还原。只动 TYPO_FIX 里的组合。"""
    if not FIX_TYPOS:
        return s
    for rx, good in _TYPO_RE:
        s = rx.sub(good, s)
    return s


def count_typos(text):
    """返回 (可自动修的次数, 拿不准需人工看的次数)"""
    a = sum(text.count(x) for x, _ in TYPO_FIX)
    b = sum(text.count(x) for x in TYPO_SUSPECT)
    return a, b


# 乱码/错码特征：UTF-8 被当 GBK/ISO 解出来的典型碎片
MOJIBAKE = re.compile(r'(Ã[\u0080-\u00bf]|â€|ä¸|å[\u0080-\u00bf]|æ[\u0080-\u00bf]'
                      r'|ï¼|ã€|Â[\u00a0-\u00bf]|ï¿½)')
# 宽口径：连续 3 个以上的 Latin-1 补充区字符（UTF-8 被当 Latin-1 解的典型形态，
# 例如 â€œâ€å¥½ —— 中文"你好"变成这样）
MOJIBAKE_WIDE = re.compile(r'[\u0080-\u00ff]{3,}')

# 私用区字符：站点用自定义字体把字形换掉时，正文里会留下 U+E000~U+F8FF
PUA = re.compile(r'[\ue000-\uf8ff]')

# 看起来像正常英文单词的东西
_WORD = re.compile(r'[A-Za-z]{2,}')


def looks_garbled(s):
    """一行里汉字+中文标点占比太低，或带典型乱码碎片，判为乱码/广告代码。

    【已修】旧版只看"汉字占比 < 35%"就删，会把纯英文台词整段吃掉，
    比如科幻/游戏/异世界文里的
        Alice: "The door is not responding to my keycard."
    现在：先看有没有典型乱码碎片；没有的话，只要这行里能数出像样的
    英文单词或数字编号，就认定是正常外文内容，保留。
    """
    if len(s) < 12:
        return False
    if MOJIBAKE.search(s) and len(MOJIBAKE.findall(s)) >= 2:
        return True
    if MOJIBAKE_WIDE.search(s):
        return True
    if PUA.search(s):
        # 字体混淆：正文里直接出现私用区字符，说明站点用了自定义字体
        return True
    good = len(re.findall(r'[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]', s))
    if good / len(s) >= 0.35:
        return False
    # 汉字少：看是不是正常外文/编号
    if len(_WORD.findall(s)) >= 3:
        return False
    if re.search(r'[A-Za-z]{2,}\s*[A-Za-z]{2,}', s):
        return False
    # 全是符号/数字的短行，多半是残渣
    return True


def detect_font_obfuscation(html):
    """借自 novel-downloader 的 decode_font 思路：
    有些站把正文里的字换成自定义字体的私用区码位，肉眼看是正常汉字，
    抓出来是一堆乱码。检测到就提醒换站。返回 True = 这页被字体混淆了。"""
    if not html:
        return False
    if '@font-face' in html or 'font-family' in html and 'data:font' in html:
        if len(PUA.findall(html)) >= 5:
            return True
    return len(PUA.findall(html)) >= 20


def merge_broken(paras):
    """有些站把一段硬拆成好几行，合并回来。

    【已修】旧版条件太松（上一段不以句末标点结尾 + 下一段 < 40 字就并），
    结果出现"连环吞"：上一段以逗号结尾时把"然后呢"并进来，合成的新段又
    没有结束标点，接着把"没人回答。"也吞了 —— 段落结构被改乱。

    现在只在"板上钉钉是断在半句"时才并：
      · 上一段以 ，、；： 结尾（明确的未完成）
      · 或者上一段以英文字母/数字结尾、下一段以小写字母开头（单词被切开）
    拿不准就不并 —— 多一个换行只是不好看，并错了是把原文改掉。
    真遇到那种把段落切得稀碎的站，用 --no-clean 原样抓。
    """
    out = []
    for p in paras:
        if out:
            prev = out[-1]
            if (len(p) < 30 and len(prev) < 300
                    and not re.match(r'[“「『（(《【]', p)):
                if re.search(r'[，、；：]$', prev):
                    out[-1] = prev + p
                    continue
                if re.search(r'[A-Za-z0-9]$', prev) and re.match(r'[a-z]', p):
                    out[-1] = prev + p
                    continue
        out.append(p)
    return out


def dedup_adjacent(paras):
    """同一段连续出现两次的，去掉后一个"""
    out = []
    for p in paras:
        if out and out[-1] == p:
            continue
        out.append(p)
    return out


def clean_paragraphs(text, chapter_title, polish=True):
    out = []
    title_plain = re.sub(r'\s+', '', chapter_title or "")
    for line in text.split("\n"):
        line = line.replace("\u3000", " ").replace("\xa0", " ").strip()
        if not line:
            continue
        if polish:
            line = polish_line(line)
        if not line or len(line) <= 2:
            continue
        if len(line) < 30 and any(n in line for n in NOISE):
            continue
        if is_ad_line(line):
            continue
        if title_plain and re.sub(r'\s+', '', line) == title_plain:
            continue
        if polish and looks_garbled(line):
            continue
        out.append(line)
    if polish:
        out = dedup_adjacent(out)
        out = merge_broken(out)
    return out


# ---------------------------------------------------------------- 解析

def pick_site(url):
    for s in SITES:
        if re.search(s["host"], url, re.I):
            return s
    return GENERIC          # 没见过的站：套用通用规则试一下


def site_by_key(key):
    for s in SITES:
        if s["key"] == key:
            return s
    return None


def parse_catalog(html, site, prefix, origin):
    pat = site["chapter"].format(prefix=re.escape(prefix))
    index, items = {}, []

    def add(url, aid, title):
        if not title:
            return
        if url in index:
            old = items[index[url]]
            if old[2] in NAV_TITLES and title not in NAV_TITLES:
                items[index[url]] = (url, aid, title)   # 真标题覆盖"开始阅读"
            return
        index[url] = len(items)
        items.append((url, aid, title))

    for m in re.finditer(pat, html, re.S):
        href, aid, title = m.group(1), m.group(2), strip_tags(m.group(3)).strip()
        add(urllib.parse.urljoin(origin, href), int(aid), title)
    oc = site.get("chapter_onclick")
    if oc:
        # 有的站目录页用 onclick="read_tz(章节号)"，地址要自己拼
        for m in re.finditer(oc, html, re.S):
            aid, title = m.group(1), strip_tags(m.group(2)).strip()
            add("%s%s/%s.html" % (origin, prefix, aid), int(aid), title)
    return items


def next_catalog_page(html, site, prefix, origin, cur=None):
    if site.get("catalog_index"):
        # 目录分页形如 /book_xxx/index_1.html、index_2.html……只往大的翻
        cur_no = 0
        m = re.search(r'index_(\d+)\.html?$', cur or "")
        if m:
            cur_no = int(m.group(1))
        best = None
        for m in re.finditer(re.escape(prefix) + r'/index_(\d+)\.html?', html):
            n = int(m.group(1))
            if n > cur_no and (best is None or n < best):
                best = n
        if best is None:
            return None
        return urllib.parse.urljoin(origin, "%s/index_%d.html" % (prefix, best))
    if not site.get("catalog_next"):
        return None
    m = re.search(site["catalog_next"].format(prefix=re.escape(prefix)), html)
    return urllib.parse.urljoin(origin, m.group(1)) if m else None


def _page_text(h, site):
    """从一个章节页里取出正文 HTML 片段。正文藏在 base64 里的站（52bqg/9bqg）
    要先解 base64；解不出来再退回普通选择器。--check 和正式抓取都走这里，
    保证两边看到的是同一份内容（旧版 --check 只用选择器，会把 base64 站误判成"不可用"）。"""
    raw = b64_content(h) if site.get("content_b64") else ""
    if not raw.strip():
        raw = extract_content(h, site)
    return raw


def extract_content(html, site):
    for pat in site["content"]:
        m = re.search(pat, html, re.S)
        if m:
            return m.group(1)
    return ""


def b64_content(html):
    """有些站把正文用 base64 藏在 JS 里：document.writeln(xx.bb('base64'))，
    直接解出来拼成 HTML 段落。"""
    out = []
    for m in re.finditer(r"\.bb\('([A-Za-z0-9+/=]{16,})'\)", html):
        try:
            out.append(base64.b64decode(m.group(1)).decode("utf-8", "ignore"))
        except Exception:
            pass
    return "".join(out)


def page_no(url):
    """章节页 URL 的页码：123.html=0，123_1.html=1，123_2.html=2"""
    m = re.search(r'/(\d+)(?:_(\d+))?\.html?$', url)
    if not m:
        return None
    return int(m.group(2) or 0)


def chapter_id(url):
    m = re.search(r'/(\d+)(?:[_-]\d+)?(?:\.html?)?$', url)
    return m.group(1) if m else None


def next_chapter_page(html, origin, chapter_url):
    """章节内分页：链接里必须带「本章编号_数字」，避免误抓「下一章」。"""
    aid = chapter_id(chapter_url)
    if not aid:
        return None
    pat = re.compile(re.escape(aid) + r'[_-]\d+')
    for m in re.finditer(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', html, re.S):
        text = strip_tags(m.group(2)).strip()
        if "下一页" not in text and "下一章" not in text:
            continue
        url = urllib.parse.urljoin(origin, m.group(1))
        if not pat.search(url) or url.rstrip("/") == chapter_url.rstrip("/"):
            continue
        return url
    # 有些站把"下一页"写在 JS 变量里：var xxx='/book_1/123_1.html'
    cur = page_no(chapter_url)
    if cur is None:
        return None
    for m in re.finditer(r"var\s+\w+\s*=\s*'([^']+\.html?)'", html):
        url = urllib.parse.urljoin(origin, m.group(1))
        if not pat.search(url):
            continue
        n = page_no(url)
        if n is not None and n == cur + 1:      # 只认"下一页"，不认上一页
            return url
    return None


def book_info(html):
    name = None
    m = re.search(r'<h1[^>]*>(.*?)</h1>', html, re.S)
    if m:
        name = strip_tags(m.group(1)).strip()
    if not name or name in SITE_NAMES or len(name) <= 2:
        m = re.search(r'<title>(.*?)</title>', html, re.S)
        if m:
            name = re.split(r'[-_|]', strip_tags(m.group(1)).strip())[0].strip()
    if name:
        name = re.sub(r'(最新章节|全文阅读|免费阅读|无弹窗|在线阅读|TXT免费.*|小说).*$', '', name).strip()
    author = None
    # 【已修 2026-12-16】梦书中文把"作者"写成"作&nbsp;&nbsp;者："，去掉 &nbsp; 再匹配，
    # 不然作者永远显示"未知"（作者名还是个 <a> 链接，正好匹配到 </a> 之前）
    head = html.replace("&nbsp;", "")
    m = re.search(r'作者[：:]\s*(?:<[^>]+>)?\s*([^<\s，,]{1,20})', head)
    if m:
        author = m.group(1).strip()
    return name or "未命名", author or "未知"


def safe_name(s):
    return re.sub(r'[\\/:*?"<>|\r\n]+', "_", s).strip() or "novel"


def _dump_json(path, obj):
    """原子写进度文件：先写 .tmp 再 os.replace。
    【2026-12-16】旧版 json.dump(open(path,"w")) 有两个毛病：文件句柄不关、
    写到一半被强杀（关机/任务管理器结束）会把 .progress 写成半截 JSON，
    下次续抓读不出来直接当新任务重下整本。改成原子写以后，最坏也只是丢最后几章进度。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(obj, fp)
    os.replace(tmp, path)


# ---------------------------------------------------------------- 搜索

def search(site, kw):
    """返回 [(书名, 目录页URL, 作者), ...]"""
    cfg = site.get("search")
    if not cfg:
        raise RuntimeError("%s 还没做搜索支持，直接把目录页 URL 给我就行" % site["name"])
    url = cfg["url"].replace("{kw}", urllib.parse.quote(kw))
    if cfg["method"] == "post":
        data = {k: v.replace("{kw}", kw) for k, v in cfg["data"].items()}
        html = fetch(url, data=data)
    else:
        html = fetch(url)
    base = site.get("origin") or ""
    if url.startswith("http"):
        base = "%s://%s" % urllib.parse.urlparse(url)[:2]
    out, seen = [], set()
    for m in re.finditer(cfg["item"], html, re.S):
        href = m.group(1)
        title = strip_tags(m.group(2)).strip()
        author = ""
        if m.lastindex and m.lastindex >= 3 and m.group(3):
            author = m.group(3).strip()
        full = urllib.parse.urljoin(base, href)
        if full in seen or not title:
            continue
        seen.add(full)
        out.append((title, full, author))
    return out


# ---------------------------------------------------------------- 自动找书源

# 内置站都搜不到时，脚本会拿这批候选站逐个试探（能不能搜到、目录有多少章）
CANDIDATES = [
    "https://www.min-yuan.com",
    "https://www.52bqg.com",
    "https://www.9bqg.com",
    "https://www.bqquge.org",
    "http://m.aiquxs.la",
    "http://www.pksge.la",
    "https://www.quanben.io",       # 只收完结书，但章节全、正文干净、0.2 秒/章
    "http://www.mcxs.la",           # 梦书中文（2026-12-16 新增）：书多，搜索走 /search.html?name=
]
# 【2026-12-14 实测后剔除】下面这些当初也在候选里，挨个测过都不可用，留着只会让
# "搜不到书"的情况多等几十秒超时：
#   xzmncy.com / bqghome.cc / 81zw2.com  首页没有搜索框，只能按分类浏览
#   biquge7.xyz                          搜索结果是 JS 动态加载，拿到的是空壳
#   biquge.info                          连接超时
#   bqg.cc（原列表里还写成了 biqg.cc）   连接挂起，一次要等 160 秒
#   twkan.com / 69shuba.com / ptwxz.com  403 拒绝访问
#   shudugu.org -> suduguu.com           换域名后仍连不上
# 以后想再试某个站不用改代码：命令里加  --extra-source https://该站域名  即可。

# 常见的搜索入口，一个站会挨个试
SEARCH_TRIES = [
    ("get", "/so/{kw}", None),
    ("get", "/search/{kw}", None),
    ("get", "/search.php?q={kw}", None),
    ("get", "/search.html?searchkey={kw}", None),
    ("get", "/search?searchkey={kw}", None),
    ("get", "/index.php?c=book&a=search&keywords={kw}", None),
    ("post", "/search/", {"searchkey": "{kw}"}),
    ("post", "/search.html", {"s": "{kw}"}),
    ("post", "/search.php", {"searchkey": "{kw}"}),
    ("post", "/search", {"keyword": "{kw}"}),
]

BOOK_HREF = re.compile(r'^/(?:[a-z0-9_-]+/)?(?:book[_-]?\d+|\d+|[a-z0-9_]{2,24})/?$', re.I)
# 【已修 2026-12-14】原来拼音/英文书名最多只认 12 个字母，quanben.io 的 /n/doupocangqiong/
# （13 个字母）被当成"不是书页"漏掉。放宽到 24 个。只在链接文字等于书名时才会用到这条规则，误伤很小。
# 【已修 2026-12-16】梦书中文的书页是 /2_2402/ 这种"数字_数字"的书号（带下划线），
# 旧规则只允许字母数字，probe_site 搜到了也挑不出来 -> 加上下划线。

TITLE_SUFFIX = re.compile(r'(最新章节|全文阅读|免费阅读|无弹窗|在线阅读|TXT下载|小说|全本)+$')

# 比较书名时把这些全忽略：空格 + 各种标点
_PUNCT = re.compile(r'[\s，。、！？；：,.!?;:（）()《》〈〉【】\[\]“”‘’\'"·…—\-~～]+')


def _norm_title(s):
    """书名归一化：去后缀 + 去标点 + 去空格。
    《勇者可以不活，但不能没活》和"勇者可以不活但不能没活"要算同一本。"""
    return _PUNCT.sub('', TITLE_SUFFIX.sub('', s or ""))


def _title_ok(text, kw):
    """书名要对得上，不能是"某某百度百科"这种挂羊头卖狗肉的。

    【已修】旧版只比"前缀 + 最多差 3 个字"，所以用户输入短书名
    （"勇者可以不活"）时，全名"勇者可以不活，但不能没活"直接被判不匹配，
    --find 就永远找不到。现在先把标点去掉再比，短书名也能命中。
    """
    t_raw, k_raw = (text or "").strip(), (kw or "").strip()
    t = _norm_title(t_raw)
    k = _norm_title(k_raw)
    if not t or not k:
        return False
    if t == k:
        return True
    if t.startswith(k) and len(t) - len(k) <= 3:      # 玄鉴仙族完整版
        return True
    if k.startswith(t) and len(k) - len(t) <= 3:
        return True
    # 短书名：原名里 kw 后面紧跟标点，说明 kw 就是主标题，多长都认
    if len(k) >= 4:
        if re.search(re.escape(k_raw) + r'\s*[，,、：:；;—\-｜|]', t_raw):
            return True
        # 归一化后是前缀，且多出来的字以常用连接词开头（但/而/之/与/和/的）
        if t.startswith(k) and re.match(r'[但而之与和的]', t[len(k):]):
            return True
    return False


def _find_book_links(html, base, kw):
    """从搜索结果页里挑出像"书籍主页"的链接"""
    out, seen = [], set()
    for m in re.finditer(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', html, re.S):
        href, text = m.group(1), strip_tags(m.group(2)).strip()
        if not text or len(text) > 40:
            continue
        if not _title_ok(text, kw):
            continue
        full = urllib.parse.urljoin(base, href)
        path = urllib.parse.urlparse(full).path
        if not BOOK_HREF.match(path):
            continue
        if full in seen:
            continue
        seen.add(full)
        out.append((text, full))
    return out[:5]


def _count_chapters(book_url):
    """把书籍主页当目录页数一下章节数；数不出来返回 0"""
    try:
        site, origin, _, _, ch = list_chapters(book_url, log=lambda s: None, delay=0)
    except Exception:
        return 0
    return len(ch)


def probe_site(base, kw, timeout=10):
    """试探一个站能不能搜到这本书。返回 (站, 书名, 目录URL, 章节数) 或 None"""
    nk = _norm_title(kw)
    base = _follow(base.rstrip("/"))
    deadline = time.time() + 40          # 一个站最多试 40 秒，别让一个死站拖慢整个搜索
    # 先按站点自己首页上的搜索表单来搜（一次命中），猜不到再退回通用搜索入口
    tries = _form_tries(base, kw, timeout) + SEARCH_TRIES[:8]
    for method, path, data in tries:
        if time.time() > deadline:
            break
        url = base.rstrip("/") + path.replace("{kw}", urllib.parse.quote(kw))
        try:
            if method == "post":
                d = {k: v.replace("{kw}", kw) for k, v in data.items()}
                html = fetch(url, data=d, timeout=timeout, retry=1)
            else:
                html = fetch(url, timeout=timeout, retry=1)
        except Exception:
            continue
        # 【已修】旧版要求 kw 原样出现在页面里，标点/空格不同就白跑一轮
        if nk not in _norm_title(html):
            continue
        for title, book_url in _find_book_links(html, base, kw):
            n = _count_chapters(book_url)
            if n >= 10:
                return (base, title, book_url, n)
    return None


_SEARCH_INPUT = re.compile(r'<input[^>]*type="(?:text|search)"[^>]*name="([^"]+)"|'
                           r'<input[^>]*name="([^"]+)"[^>]*type="(?:text|search)"', re.I)


def _form_tries(base, kw, timeout):
    """读站点首页的搜索表单，照它实际的方式提交，返回可直接拼进 SEARCH_TRIES 的尝试项。
    【2026-12-14 新增】quanben.io 对不存在的路径不报 404 而是挂住，按固定顺序猜
    搜索路径要白等 6 轮才轮到它真正用的 /index.php?c=book&a=search&keywords=；
    读表单一次就对，还顺带带上隐藏字段（c=book、a=search 这类）。"""
    out = []
    try:
        html = fetch(base + "/", timeout=timeout, retry=1, cache=True)
    except Exception:
        return out
    host = urllib.parse.urlparse(base).netloc.lower()
    for form in re.finditer(r"<form([^>]*)>(.*?)</form>", html, re.S | re.I):
        attrs, body = form.group(1), form.group(2)
        m = _SEARCH_INPUT.search(body)
        if not m:
            continue
        field = m.group(1) or m.group(2)
        act = re.search(r'action="([^"]*)"', attrs, re.I)
        act_raw = act.group(1) if act else ""
        # 【已修 2026-12-16】有的站把登录框放在搜索框前面（mcxs.la / xhytd.com），
        # 旧版碰到第一个带文本框的 form 就 break，拿到的是登录表单，搜索永远对不上。
        # 带 password 输入框、或者 action 里写着 login/register 的，直接跳过接着找。
        if re.search(r'type="password"', body, re.I) \
                or re.search(r'login|logon|signin|signup|register|logout', act_raw, re.I):
            continue
        action = urllib.parse.urljoin(base + "/", act_raw)
        u = urllib.parse.urlparse(action)
        if u.netloc.lower() != host:
            continue
        hidden = dict(re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', body, re.I))
        hidden.pop(field, None)
        path = (u.path or "/") + (("?" + u.query) if u.query else "")
        if re.search(r'method="post"', attrs, re.I):
            d = {k: v for k, v in hidden.items()}
            d[field] = "{kw}"
            out.append(("post", path, d))
        else:
            q = urllib.parse.urlencode(hidden)
            parts = [p for p in (u.query, q, field + "={kw}") if p]
            out.append(("get", (u.path or "/") + ("?" + "&".join(parts) if parts else ""), None))
        break
    return out


def _kw_variants(kw):
    """书名搜不到时的备用关键词。
    很多站只认完整书名，或者只认主标题（副标题搜不出来），
    所以准备几种改写再挨个试。"""
    out = [kw]
    # 去掉标点（副标题前的逗号/冒号常让搜索失效）
    plain = _PUNCT.sub('', kw).strip()
    if plain and plain not in out:
        out.append(plain)
    # 主标题：逗号/冒号/破折号/空格之前的那一截
    head = re.split(r'[，,：:；;—\-｜|]', kw)[0].strip()
    if len(head) >= 3 and head not in out:
        out.append(head)
    # 去掉书名号
    no_mark = kw.replace("《", "").replace("》", "").strip()
    if no_mark and no_mark not in out:
        out.append(no_mark)
    return out[:4]


def find_sources(kw, extra=(), log=None):
    """在所有候选站里找这本书，按章节数从多到少排。
    【已修】原书名搜不到会自动换几种改写再试（去标点 / 只用主标题 / 去书名号）。"""
    bases = list(CANDIDATES) + list(extra)
    for variant in _kw_variants(kw):
        results = []
        with ThreadPoolExecutor(max_workers=8) as ex:
            for r in ex.map(lambda b: probe_site(b, variant), bases):
                if r:
                    results.append(r)
        if results:
            results.sort(key=lambda x: -x[3])
            # 【已修 2026-12-14】有书名完全一样的结果时，把"名字开头一样、其实是另一本书"
            # 的结果去掉（搜《斗破苍穹》时 52bqg/9bqg 会给出《斗破苍穹之大世界》，838 章的另一本书）。
            nk = _norm_title(variant)
            exact = [r for r in results if _norm_title(r[1]) == nk]
            if exact and len(exact) < len(results):
                dropped = [r[1] for r in results if r not in exact]
                if log:
                    log("剔除了名字相近但不是同一本的书：%s" % "、".join(sorted(set(dropped))))
                results = exact
            if log and variant != kw:
                log("原名搜不到，改用「%s」找到了" % variant)
            return results
    return []


# ---------------------------------------------------------------- 成书体检

def _parse_txt(text):
    """把 TXT 拆成 [(标题, [段落...]), ...]，兼容两种排版：
    旧版正文行带全角缩进；新版顶格、章节之间用空行分隔。"""
    if "　　" in text:
        chapters, cur = [], None
        for l in text.split("\n"):
            if l.startswith("　　"):
                if cur is not None:
                    cur[1].append(l[2:])
            elif l.strip():
                cur = (l.strip(), [])
                chapters.append(cur)
        if chapters and chapters[0][0].startswith("《"):
            chapters = chapters[5:]           # 跳过书名/作者/来源/时间/章数这几行
        return chapters
    blocks = [b for b in re.split(r'\n\s*\n', text) if b.strip()]
    if not blocks:
        return []
    rest = blocks[1:]                     # 首块是书名/作者/来源/时间
    chapters = []
    k = 0
    while k < len(rest):
        title = rest[k].strip()
        ps = []
        if k + 1 < len(rest):
            ps = [x.strip() for x in rest[k + 1].split("\n") if x.strip()]
            k += 1
        chapters.append((title, ps))
        k += 1
    return chapters


# 【清理 2026-12-14】这里原来还有三个常量 DUP_BAD / PN_END / CANNOT_END，定义了但
# 从来没被任何代码用到。DUP_BAD（的的/了了）本来打算在 --verify 里报"虚词打重"，
# 后来拿起点原稿核对过：《江湖》前 76 章起点原稿里就有 9 处"坐在在/是是是"，
# 是作者自己的笔误，不是站方弄脏的 —— 报出来只会让人误以为是抓取出了问题。
# 所以不实现这个检查，手册里也不再声称 --verify 能查它。真正判断"是不是原文"
# 用 --vs-qidian。


# 中文里根本不能用来结尾的字：出现在段末 = 这句被截断了（text_quality 用）
# 段末出现这些，才是真的断在半句（"活像个游魂野鬼"这种名词结尾很正常，别报）
STRICT_END = "的得和与及或但而因把被将使让给从向对于在是么很"

def text_quality(chapters):
    """扫成书里可信度高的结构性问题：广告水印、标签残留、引号不成对、
    结尾被截断、乱码。（中文错字靠正则查不准，只能拿原文对照，这里不瞎报）

    【已修 2026-12-14】旧版按"段"查引号，一本多段长对话的书会刷出几千条假警报
    （作者习惯：一段话分好几段写，只在第一段开头打“、最后一段结尾打”，
    这种写法完全合法，旧版逐段查就全报错）。
    现在先查整章引号总数是否平衡；平衡就不逐段报。
    截断判定也收紧了：只有段末落在"的地得/把被将/因为"这类
    根本不能收尾的字上才报，"活像个游魂野鬼"这种正常结尾不报。
    """
    issues = {"广告水印": [], "标签/符号残留": [], "引号不成对": [],
              "疑似截断": [], "乱码": [], "字体混淆": []}
    for idx, (t, ps) in enumerate(chapters):
        # 【再修 2026-12-14】作者习惯把一段长对话拆成好几段写，只在最早那段打“、
        # 最后那段打”。逐段查就等于全报错。这里只按"整章左右引号总数"判定，
        # 差值 ≥3 才当真的缺口报（差 1~2 的多是拆段时掉的，不影响阅读）。
        n_l = sum(p.count("“") for p in ps)
        n_r = sum(p.count("”") for p in ps)
        if abs(n_l - n_r) >= 3:
            issues["引号不成对"].append((idx, "", "本章左引号 %d 个、右引号 %d 个" % (n_l, n_r)))
        for k, p in enumerate(ps):
            if re.search(r'\d{9,}|[a-zA-Z0-9-]{2,}\.(com|cn|net|org|la)\b|QQ群|公众号', p):
                issues["广告水印"].append((idx, "", p[:60]))
            if re.search(r'</?[a-zA-Z]+[^>]*>|&[a-z]{2,6};|\*\*|##|【\s*】', p):
                issues["标签/符号残留"].append((idx, "", p[:60]))
            if len(p) > 15 and p[-1] in STRICT_END and not re.search(r'[A-Za-z0-9]$', p):
                issues["疑似截断"].append((idx, "", p[-40:]))
            if MOJIBAKE.search(p) or MOJIBAKE_WIDE.search(p):
                issues["乱码"].append((idx, "", p[:60]))
            if PUA.search(p):
                issues["字体混淆"].append((idx, "", p[:60]))
    return issues


def verify_txt(path, strip=False):
    """成书体检：空壳章、防盗投毒章、错字/乱码/多余标点。
    strip=True 时另存一份去掉可疑章节的干净版。"""
    text = open(path, encoding="utf-8-sig").read()
    body = _parse_txt(text)

    where = {}
    for i, (t, ps) in enumerate(body):
        for p in set(ps):
            # 太短的、或者【系统提示】这类固定台词不算投毒特征
            if len(p) < 60 or p.startswith(("【", "（", "(", "「", "『", "〔")):
                continue
            where.setdefault(p, set()).add(i)
    suspect = {}
    for p, idxs in where.items():
        if len(idxs) >= 3:
            for i in idxs:
                suspect[i] = suspect.get(i, 0) + 1

    bad = []
    for i, (t, ps) in enumerate(body):
        chars = sum(len(p) for p in ps)
        flags = []
        if len(ps) <= 2 or chars < 60:
            if ps and any(k in "".join(ps) for k in ("源站暂缺", "本章占位")):
                flags.append("留空的缺章（抓取时源站没正文，重跑同一命令会自动补）")
            else:
                flags.append("内容过短/空壳")
        if suspect.get(i, 0) >= 3:
            flags.append("有 %d 段长段落和别的章节一模一样（疑似防盗投毒）" % suspect[i])
        if flags:
            bad.append((i, t, len(ps), chars, flags))

    print("文件：%s" % path)
    print("章节数：%d   总字数：%d" % (len(body), len(text)))
    if not bad:
        print("内容体检：没有发现空壳章或投毒章 ✓")
    else:
        print("内容体检：发现 %d 个可疑章节" % len(bad))
        for i, t, n, c, flags in bad[:40]:
            print("  第 %d 章  %s  (%d 段/%d 字)  %s"
                  % (i + 1, t[:30], n, c, "；".join(flags)))
        if len(bad) > 40:
            print("  ... 还有 %d 个" % (len(bad) - 40))
        print("处理办法：标“留空的缺章”的是抓的时候源站没正文（转码中），"
              "过几天重跑抓取命令就能补上；标“内容过短”的多半是最新章节被正版投毒，"
              "过几天重跑抓取命令就能补上；也可以用 --strip 生成去掉它们的干净版")

    # ---- 文字质量体检 ----
    issues = text_quality(body)
    names = {"广告水印": "广告/网址/水印", "标签/符号残留": "残留的 HTML/Markdown 符号",
             "引号不成对": "引号不成对（可能被截断或混入防盗内容）",
             "疑似截断": "结尾没有标点（可能被截断）", "乱码": "乱码",
             "字体混淆": "字体混淆（站点用自定义字体换字形，这站不能要）"}
    total = sum(len(v) for v in issues.values())
    print("\n文字体检：%s" % ("干净 ✓" if total == 0 else "发现 %d 处可疑" % total))
    for k, label in names.items():
        v = issues[k]
        if not v:
            continue
        print("  %s  共 %d 处，前 5 例：" % (label, len(v)))
        for idx, extra, sample in v[:5]:
            print("    第 %d 章 %s | %s" % (idx + 1, extra, sample[:56]))

    if strip and bad:
        drop = {i for i, *_ in bad}
        out = []
        for i, (t, ps) in enumerate(body):
            if i in drop:
                continue
            out.append("\n\n%s\n\n" % t + "".join("%s\n" % p for p in ps))
        newp = os.path.splitext(path)[0] + "_clean.txt"
        with open(newp, "w", encoding="utf-8-sig", newline="\n") as f:
            f.write("\n".join(text.split("\n")[:5]))
            f.write("\n")
            f.write("".join(out))
        print("已生成干净版：%s（去掉 %d 章）" % (newp, len(drop)))

    # ---- 伪原创错词体检 ----
    na, nb = count_typos(text)
    if na or nb:
        print("\n伪原创错词：可自动修 %d 处，另 %d 处拿不准需人工看" % (na, nb))
        print("  说明：min-yuan（小原）会把词换成反义词规避版权检测，"
              "比如 所有->所没、眼前->眼后、圣女->圣男。")
        print("  修法：python 小说搜索器.py --repolish \"%s\"" % path)
        if nb:
            print("  拿不准的：%s" % "、".join(
                "%s x%d" % (w, text.count(w)) for w in TYPO_SUSPECT if text.count(w)))
    return bad


def repolish_file(path):
    """对已经抓好的 TXT 重新跑一遍清洗规则（不重新下载）。
    改了清洗规则后可以把旧文件提纯，也可以拿来洗别的工具给的脏 TXT。"""
    text = open(path, encoding="utf-8-sig").read()
    chapters = _parse_txt(text)
    head = ""
    first = re.split(r'\n\s*\n', text, maxsplit=1)[0].strip()
    if first.startswith("《") or first.startswith("书名"):
        head = first
    out, changed, dropped = [], 0, 0
    for t, ps in chapters:
        nt = clean_title(polish_line(t))
        clean_ps = []
        for p in ps:
            np = polish_line(p)
            if not np or looks_garbled(np) or is_ad_line(np):
                dropped += 1
                continue
            if np != p:
                changed += 1
            clean_ps.append(np)
        clean_ps = dedup_adjacent(clean_ps)
        out.append("\n\n%s\n\n" % nt + "".join("%s\n" % p for p in clean_ps))
    bak = path + ".bak"
    os.replace(path, bak)
    with open(path, "w", encoding="utf-8-sig", newline="\n") as f:
        if head:
            f.write(head + "\n")
        f.write("".join(out))
    print("重新清洗完成：%d 章，改动 %d 段，丢掉 %d 段（广告/乱码）"
          % (len(chapters), changed, dropped))
    print("原文件已备份为：%s" % bak)


def probe(catalog_url, tail=8):
    """抓之前先体检：多少章、最后几章能不能用、该跳过最新几章"""
    site, origin, name, author, chapters = list_chapters(catalog_url, log=lambda s: None)
    print("书名：《%s》   作者：%s" % (name, author))
    print("站点：%s" % site["name"])
    print("目录共 %d 章" % len(chapters))
    print("第一章：%s" % chapters[0][2])
    print("最后一章：%s" % chapters[-1][2])
    print("--- 检查最后 %d 章能不能用 ---" % tail)
    bad_tail, warn = 0, []
    for c in reversed(chapters[-tail:]):
        try:
            h = fetch(c[0])
            paras = clean_paragraphs(strip_tags(_page_text(h, site)), c[2])
            bad = is_junk(paras)
        except Exception:
            paras, bad = [], True
        flag = "不可用（转码中/空）" if bad else ("OK" if len(paras) >= 5 else "段落很少，建议人工看一眼")
        print("  %-42s 段数=%-4d %s" % (c[2][:40], len(paras), flag))
        if bad:
            bad_tail += 1
        else:
            break
    if bad_tail:
        print("结论：最新 %d 章还没转码完，正式抓的时候加  --skip-latest %d" % (bad_tail, bad_tail))
    else:
        print("结论：最新章节正常，可以直接抓（不用加 --skip-latest）")
    if site["key"] in ("aiquxs", "pksge"):
        print("提醒：%s 的最新 7-21 章可能被正版投毒（前半段真文+后半段别的书），"
              "建议加 --skip-latest 20" % site["name"])
    return bad_tail


# ---------------------------------------------------------------- 给 AI 的手册

AI_GUIDE = r"""
=====================================================================
  给 AI 助手的执行手册
  用户的原话一般只有一句："帮我下载一下《某某小说》的 txt"
  你照下面 6 步做完，把 TXT 交给用户。全程不要问用户问题。
=====================================================================

【第 0 步 确认环境】
  - 需要 Python 3（Windows 上命令是 python，mac/Linux 是 python3）
  - 本脚本只用标准库，不要 pip install 任何东西
  - 假设脚本路径是  S = <本文件所在目录>/小说搜索器.py
  - 想先看这手册：python S --guide

【第 1 步 找书：先自动找，找不到再手动搜】
  最省事（用户给了起点链接，比如 https://m.qidian.com/book/1045345742/ ）：
    python S "<起点链接>" --out "<书名>.txt"
    一条命令做完：认书名作者 -> 找源 -> 抓 -> 自动拿起点免费章核对。用户平时就是
    在起点看免费章再来下 TXT 的，所以优先问自己"有没有起点链接"，有就用这条。
  首选（只有书名时，一次试十几个站，自动比章节数）：
    python S --find "书名"
  它会打印"可用书源 + 章节数"，章节多的排前面。
  手动搜（某个站单独搜）：
    python S --search "书名" --site minyuan
    python S --search "书名" --site bqg52      （52bqg.com）
    python S --search "书名" --site bqg9       （9bqg.com）
    python S --search "书名" --site bqquge     （笔趣阁，常被封）
  - 搜到多个同名书时，看"作者"字段对不对，选作者对的那个
  - 全部搜不到 → 告诉用户"这些站都没有这本书"，不要瞎编 URL

【第 2 步 选站：章节多的当主站，另一个留着当备用站】
  - 主站 = --find 里章节数最多的那个，但**先看它干净不干净**（见坑 25）：
      bqquge  正文最干净，但经常封爬虫、也常常没有这本书
      min-yuan 章节最全；有的书做了伪原创改写（--verify 报 N 处），有的书 0 处
      9bqg    正文干净，但部分章节是投毒章/拼凑章（脚本会自动拒绝）
      52bqg   章节少几十到几百章，适合当备用站，而且经常连不上
      mcxs    梦书中文（2026-12-16 新增），书多、目录全，水印由默认清洗删掉
  - 想省事：先用章节最多的站抓，抓完 --verify 看"可自动修 N 处"；
    N 大于 20 就换 bqquge 重抓，N 是 0 就直接用这份。
  - 备用站用 --fallback 传进去，主站某章是空壳时自动补（见坑 11、坑 23）。
  - 抓完务必跑 --verify，投毒章会被标出来

【第 3 步 体检：最新章节能不能用（这一步不能省）】
    python S --check <目录页URL>
  它会检查最后 8 章，并直接告诉你该加 --skip-latest 几。
  - 出现"正在转码中，请稍后再试" → 这些章没内容，必须跳过
  - aiquxs / pksge 这两个站 → 无论如何都加 --skip-latest 20（正版防盗投毒）
  - min-yuan / 52bqg / 9bqg → 一般不用跳，按 --check 的结论来

【第 4 步 正式抓】
    python S <主站目录页URL> --out "<书名>.txt" --fallback <备用站目录页URL>
  - 默认 16 路并发 + 长连接 + gzip 压缩，实测 400 章约 19 秒（20 路并发）
    旧版同样 400 章要 40 秒左右，别再按老数字估时间
  - 嫌慢：--jobs 24；不要超过 32，会被站限流
  - 书特别长（2000 章以上）可以分段：--parts 4
    会自动切成 4 个 TXT（书名_1.txt ~ 书名_4.txt），抓完一段就能先看一段
  - 正文清洗默认开着（去广告行、统一直引号/省略号、合并被拆碎的段落、
    删乱码行）。想要原样不洗：--no-clean
  - 章节标题默认会洗掉"（求月票）/（月票加更）/感谢盟主【xxx】"这类噪声，
    标题原样保留就加 --raw-titles
  - 章节页有本地缓存（脚本同目录的 .xs_cache/），重试、断点续抓、
    重新清洗时直接读盘，不再联网。缓存占空间就 --clear-cache 清掉
  - --fallback 的作用：主站某章是空壳（见坑 11），自动去备用站抓同一章补上
  - 中途断了不要紧：重跑同一条命令会从断点接着抓，已抓的不会重复
  - 抓取期间不要同时跑别的抓取任务

【第 5 步 验收（必须做）】
  1) 看结尾的"完成：成功 X 章，失败 Y 章"
     Y > 0 → 再跑一遍第 4 步的命令补抓（失败的章会自动重试）
  2) 成书体检：
       python S --verify "<书名>.txt"
     它会报出"空壳章 / 可疑重复章 / 乱码章 / 字体混淆章"。
     · 报"字体混淆" = 这站用自定义字体把字换掉了，肉眼看正常、扒下来是乱码，
       这个站直接弃用，换 --find 里的下一个站重抓
     确认是广告或作者感言的可以删掉：
       python S --verify "<书名>.txt" --strip
  3) 打开 TXT 抽三处看：开头第一章、中间随便一章、最后一章
     确认：没有"正在转码中"、没有别的书的名字混进来、段落正常换行

【第 6 步 交付】
  - 文件在 --out 指定的位置，UTF-8 带 BOM，手机和电脑都能直接打开
  - 用 present_files 把 TXT 发给用户，并说明：书名、作者、章节数、
    有没有跳过的最新章节（跳过的过几天重跑同一条命令就能补上）

---------------------------------------------------------------------
【踩过的坑，别再踩】
  1. 章节顺序以脚本解析出的顺序为准，不要自己按标题里的"第N章"重排
     —— bqquge 的标题编号有错乱（"第191章"会夹在第524章后面）
  2. min-yuan 分卷重新编号，一本书里会出现好几个"第1章"，这是正常的
  3. min-yuan 目录第一条常常是"马上阅读"按钮，脚本会自动换成真标题
  4. 这些站的"TXT下载"按钮全是假的，页面根本没有下载链接，只能抓正文
  5. aiquxs 没有浏览器 UA 会被 Cloudflare 拦，脚本已内置 UA，别自己改
  6. 手机上跑不了这个脚本，抓取必须在电脑上做，手机只负责看 TXT
  7. 不要把抓取逻辑塞进用户的 Electron 摸鱼小窗，用户明确不要那样
  8. 报"被站点重定向到 www.google.com" = 并发太高被封了。
     等 10~30 分钟，用 --jobs 4 重跑同一条命令（进度已保存，会续抓）
  9. 书特别长想更快：--parts 4
 10. 同一本书不要同时开两个进程抓同一个输出文件，会互相覆盖进度
 11. min-yuan 对"字数太少"的章节不显示正文，页面只有一句
     "本章由于字数太少，暂不显示"。脚本会把它当空壳跳过，
     所以一定要配 --fallback 让备用站补，否则书里会缺章。
 12. 52bqg / 9bqg 的正文是 base64 藏在 JS 里（document.writeln(xx.bb('...'))），
     目录分页用 onclick="read_tz(章节号)"，一章还分好几页。
     脚本都已处理，但你要是自己写正则，千万别只匹配 href。
 13. 52bqg 的章节数常常比 min-yuan 少很多（同一本书 830 vs 1190），
     所以它适合当备用站，不适合当主站。
 14. 有的站目录标题和正文错位一章（标题写"第二章 恶作剧"，正文其实是第一章）。
     脚本会自动用正文第一行的"第N章XXX"当标题，所以看到标题和目录不一样别慌，
     那是在纠正错位。
 15. 备用站也可能被限流（连接超时）。这时 --fallback 会提示"备用站不可用"，
     等 10~30 分钟重跑同一条命令即可，进度不会丢。
 16. 有的站会把同一章放两遍（比如目录前 50 章在后面又重复一次）。
     脚本按内容指纹自动跳过重复章，日志里会写"和前面某章内容一模一样"。
     重复指纹存在 <输出文件>.fp 里，续抓时靠它接着去重，别删。
 17. 用户输入的可能是短书名（"勇者可以不活"），--find 会自动试几种改写
     （原名 / 去标点 / 只用逗号前的主标题 / 去书名号），所以短书名也能找到。
     但"剑来"这种会被"剑来百度百科"骗到的情况要挡住，匹配规则别再放宽。
 18. 正文里出现 `（）` 空括号不是 bug —— 已经拿起点原文逐字核对过，
     《异度旅社》作者本人就这么写（普通人（）、一个人类（）），
     起点章节标题里也有"异种族丧葬文化（）""幼龙（）"。别去删它。
 19. 纯英文段落不是乱码。科幻/游戏/异世界文里常有整句英文台词，
     旧版因为"汉字占比低于 35%"把它们整段吃掉了，现在已经修好，别改回去。
 20. 【重点】min-yuan（小原）做了"伪原创"改写：它用同义/反义词替换正文来规避
     正版站的版权检测。实测《异度旅社》里有 200 多处：
       所有->所没   眼前->眼后   圣女->圣男   低沉->高沉   崇高->崇低
       冰冷->冰热   诸多->诸少   强行->弱行   塞进->塞退   冷却->热却
       好像->坏像   有些->没些   一下->一上   下来->上来   效果->没效
     注意这是**词级替换**（还带成对的字一起换），不是简单的字符密码，
     所以没法用一张映射表 100% 还原。脚本只把上表里"中文里根本不成立"
     的组合自动还原（--no-fix-typos 可关），其余在 --verify 里报出来。
     更稳的做法：主站用 bqquge（正文最干净），min-yuan 只当备用站补缺的章节。
     另外 9bqg 也有问题 —— 它部分章节是"投毒章"（前半段是真文，后半段是别的书），
     --verify 会报"有 N 段长段落和别的章节一模一样"。
 21. 章节页有本地缓存（脚本同目录的 .xs_cache/）。重试、断点续抓、重新清洗
     直接读盘，不再联网。缓存占地方就 --clear-cache 清掉。
 22. 【重点】续抓会乱序。断点续抓时补上的章节是**追加到文件末尾**的，所以
     重跑完可能看到"第 34 章"跑到最后一章后面。脚本现在抓完会自动按目录顺序
     重排并合并重复条目（日志打"已按目录顺序重排"）。要手动排已经抓好的旧文件：
       python S --resort "<书名>.txt" --resort-by <目录页URL>
     重排只动顺序和重复条目，不改一个字，标题统一用目录里的写法（更准）。
 23. 【重点】备用站可能给"拼凑章"：9bqg 有时一章里混进十几个不同小说的段落，
     再撒一条"【】c0，更新快，无弹窗！"水印。这种比缺章更恶心，脚本现在
     判定后一律不要（日志打"备用站第 N 章的内容是拼凑货，不要"）。
     抓不到的章不会再静默消失，而是在原位留一行
     "（本章正文源站暂缺，下次重跑同一命令会自动补齐。）"，章号不断档。
     用户问到就直说这一章缺，别拿假内容糊过去。
 24. 引号体检已改成"按整章左右引号总数"判定，差 ≥3 才报。这类书的作者习惯
     把一段长对话拆成好几段写，只在最早那段打“、最后那段打”，逐段查会刷出
     几千条假警报 —— 别改回去，也别拿这个当成"书有问题"的结论。
 25. 同一个站对不同书的干净程度不一样，别一刀切：
        《异度旅社》(min-yuan) → 约 200 处词级伪原创（重灾区）
        《江湖都是前女友？》(min-yuan) → 0 处，段落和起点原样命中 95.7%，
        剩下 4% 是小原把句子润色得更长，不是错字。
     判断方法：抓完跑 --verify，看"伪原创错词：可自动修 N 处"。N=0 就说明这站
     这本书干净，可以放心用 min-yuan 当主站。
 26. 【坑，踩过】章节目录里可能有两章**副标题撞车**：小原这本书就有
     "第七章 一神三山，四海七绝！" 和 "第八十章 一神三山，四海七绝！" 两条
     （站里把第七章的标题错安到第八十章）。重排时如果比对键把"第X章"削掉，
     这两章会被当成同一章合并 —— 138 段那章顶掉了 76 段的真第七章，章节直接
     少一章。现在 _title_key 保留"第X章"编号、只摘掉【求追读】这类噪声括号，
     两章各归各位。改这个函数前先想清楚这件事。
 27. 【新功能】跟起点原文对照，判断"这站给的是原文还是改写版"：
       python S --vs-qidian "<书名>.txt" --qidian-book <起点书号>
     实测做法（自己重写一遍时照这个来，别踩）：
       · www.qidian.com 的章节页被腾讯云 WAF 拦死，只有 m.qidian.com 能抓
       · 起点手机版正文不在 HTML 里，藏在页面 JSON 字符串里，段落用
         \u003cp> 分隔，要替回 <p> 再去标签
       · 目录 https://m.qidian.com/book/<书号>/catalog/ 一次能给全部章节 ID
       · 只有前 70~80 章网页端能读全文，之后都只有 80 来字的试读（防盗），
         所以"目录标免费"不等于能比 —— 要按正文长度 > 500 字来筛
       · 判定指标用"起点每个段落是否原样出现在我们的文件里"，**不要用单字
         diff**：断句差异会把 diff 带跑偏，报出一堆假替换，看着像满书错字
 28. 这一轮（2026-12-14《江湖都是前女友？》）的实测数字，作为参照：
       · 小原 916 章抓完 96 秒（20 路并发 + 缓存）
       · 起点对照 12 章：起点 1232 段里 1171 段原样命中 = 95.0%，
         逐字一致 94.5%~100%，"伪原创错词 0 处" → 这站这本书是干净的原文
       · 剩下的 5% 差异是改写：如第 2 章起点"别告诉别人…也不能让五家知道"
         → 小原"只能有你一人知道"；第 60 章把"平时冷若冰霜的督主"扩成
         "本就冷若冰霜俊美迫人的督主…"。这类改写在 diff 里长得像错字，
         其实是站方润色，别当 bug 去"修"

---------------------------------------------------------------------
【正文清洗规则（默认开，用户很在意这块，别关）】
  关于省略号（踩过坑，重点看）：
    - 这书的作者本人就是用 4 个英文点 `....` 当省略号写的，起点原文一模一样。
      已实测核对：起点第1章 102 段，我们抓到 88 段逐字相同，剩下的是起点后来改过稿。
    - 所以默认 --dots keep：`....` 原样保留，跟起点/QQ阅读看到的一致。
      不要去"美化"成 `……`，用户会觉得省略号突然变多变重，看着别扭。
    - 想要规范化排版才加 --dots cn，那会把 `....` 统一成 `……`。
  真正要处理的是"拆字防屏蔽"（作者躲审核把人名拆开）：
    - 2 个点夹在两个汉字中间 -> 直接删：露..比 -> 露比
    - 单个点夹在两个汉字中间，两侧是常用虚词 -> 删：操.你.妈 -> 操你妈
    - 单个点夹在两个非常用字中间 -> 是外文译名，转间隔号：蓬斯.贝内 -> 蓬斯·贝内
  其它统一：
    - 。。。 / 三个以上中文省略号 -> ……
    - ……。 -> ……
    - 叠标点：，，， -> ，；！！！！ -> ！！；句首多出来的标点删掉
    - 中文句子里的半角 , ; : ? ! -> 全角
    - 直引号 " " -> “ ”；中文里的直单引号 ' ' -> ‘ ’；引号打反的 “H“ -> “H”
    - <<书名>> -> 《书名》；［］ -> 【】；段尾多出来的 》
    - 单个破折号 - 或 — 补成 ——
  排版：
    - 段落顶格写，不加全角缩进（阅读器自己会缩进，TXT 里留白更干净）
    - 章节之间空两行，正文段落一行一段
    - 合并被拆碎的段落只在"上一段以 ，、；： 结尾"时才做。
      旧版条件太松，会连环吞段（把"然后呢"并进来，合成的新段又没结束标点，
      接着把"没人回答。"也吞了）。宁可多一个换行，也不要改乱原文结构。
  章节标题（默认洗，--raw-titles 可关）：
    - 删掉 （求月票）/（月票加更）/（求订阅）/感谢盟主【xxx】 这类噪声
    - 保留有意义的括号：（一）（4）（被动）（无误）（大章）
  丢掉的：
    - 广告行、公众号/QQ群、网址、"本章未完/点击下一页"、作者求票求赏
      注意判定是收紧过的：整行里带网址/群号，只有"去掉网址后剩不到 6 个字"
      才算广告。"他在www.example.com注册了账号。"这种正文句不会被误删。
    - 汉字占比低于 35% 且数不出 3 个以上像样英文单词的行（乱码/代码）
    - 和上一段完全一样的段落（去重）
  用户明确要求：多余标点要"删掉"，不是"换成省略号"。改清洗规则时守住这条。

---------------------------------------------------------------------
【怀疑文字不准时怎么核对原文】
  最省事：一条命令自动比（见坑 27）：
    python S --vs-qidian "<书名>.txt" --qidian-book <起点书号>
  手动核对时记着：
  - 章节页（手机版能直接抓，前 70~80 章免费）：
      https://m.qidian.com/chapter/<书号>/{章节ID}/
  - 章节 ID 从目录页拿：https://m.qidian.com/book/<书号>/catalog/
  - www.qidian.com 有腾讯云 WAF，直接抓会被拦，必须走 m.qidian.com
  - 起点手机版正文藏在页面 JSON 里（段落用 \u003cp> 分隔），不在 HTML 标签里，
    只按 <div> 抓是空的 —— 这是最常见的一次"抓不到"的原因
  - 起点只有前 70~80 章给全文，后面是 80 来字试读，只能拿来当校对样本

---------------------------------------------------------------------
【2026-12-14 这一轮修掉的问题（都验证过了，别改回去）】
  1. 续抓补的章会追加到文件末尾导致乱序 → 抓完自动按目录重排（--resort 可手动）
  2. 章节目录里两章副标题撞车（第七章/第八十章 都叫"一神三山，四海七绝"）
     → 比对键保留"第X章"，别再把编号削掉，否则两章合并、少一章（坑 26）
  3. 备用站（9bqg）会拼"垃圾章"：水印 + 十几个别的书的段落混一起
     → is_junk_fb 判定后拒收；抓不到的章原位留一行空位说明，章号不断档
  4. 引号体检按整章总数判（差 ≥3 才报），逐段查会刷出 466 条假警报
  5. 新增 --vs-qidian：拿起点官方免费章做段落级核对，自动给"是不是原文"的结论
  6. AI 手册补了坑 22~28（乱序、拼凑章、引号误报、每本书干净程度不同、
     标题撞车、起点对照的正确姿势）
  7. 站点"换域名"不再被当成封爬虫（xbiquge.la→ibiqugu.net 这类跳转会自动跟过去）；
     只有被甩到 google/bing 才算封
  8. 搜书改成先读站点首页的搜索表单再提交，--find 从 61 秒降到 30 秒，
     以前搜不到的 aiquxs / quanben.io 现在能搜到
  9. 剔除"名字开头一样的另一本书"：搜《斗破苍穹》时 52bqg/9bqg 给的
     《斗破苍穹之大世界》会被自动丢掉；只有书名完全对得上的结果才保留
  10. 目录页只列一部分（quanben.io 1646 章只给 47 条）→ 章节地址是连号的就按编号补齐，
     标题在抓正文时从页面 h1 取
  11. 高并发被限流导致失败的章，抓完自动改 4 路再补一遍，不用手动重跑
  12. --check 以前对"正文藏在 base64 里"的站（52bqg/9bqg）会误报"不可用"，已修
  13. 新增 --extra-source https://某站  ：--find 时临时多加一个候选站，不用改代码
  14. 并发建议：默认 16 最稳（916 章 72 秒）；24 路有时会被限流（失败 30 多章、
      反而要 220 秒），别超过 20

【候选站 2026-12-14 实测】能用的 7 个在 CANDIDATES 里；测过不能用的（没搜索框、
  JS 加载搜索结果、403、超时）已从候选里拿掉，清单见 CANDIDATES 下面的注释。

【2026-12-16 这一轮】从 GitHub so-novel 的 29 个书源里又测出 1 个能用的：梦书中文
  mcxs.la（加入 SITES + CANDIDATES）。顺手修了测它时踩到的 4 个坑：
  1. _fill_sequential 遇到"章节号是稀疏大数字"的站（梦书 1600万~5500万）会先造
     3800 万个整数的列表，直接卡死 → 先算缺口数量，超过 20000 直接不补。
  2. _form_tries 碰到"登录表单排在搜索表单前面"的站（mcxs.la / xhytd.com）会拿错
     表单 → 带 password 或 action 含 login/register 的 form 跳过继续找。
  3. BOOK_HREF 不认 /2_2402/ 这种带下划线的书号 → 允许下划线。
  4. 梦书的中文站水印（"天才一秒记住本站地址"）和章末"章节错误，点此报送"提示
     加进 AD_LINE，默认清洗直接删掉。
  其他测过不可用的（so-novel 清单里）：ibiqugu.net / 99wx.info / xbiquwk.com /
  ujxsw.org / yeudusk.com / quanben5.com / 0xs.net / dongtanxs.com 搜索靠 JS；
  biquge365.net 搜不到；96dushu.com 章节 403；linovelib.com 是轻小说站。

---------------------------------------------------------------------
【成书体检能查什么】（--verify）
  - 空壳章（转码中/字数太少）
  - 投毒章（多段长段落和别的章一模一样）
  - 引号不成对（按整章左右引号总数判，差 ≥3 才报；逐段查全是假警报）
  - 广告水印（9 位以上数字、网址、QQ群、公众号）
  - HTML/Markdown 残留（<div>、&nbsp;、** 之类）
  - 引号不成对（可能被截断或混入防盗内容）
  - 结尾没标点的段落（可能被截断）
  - 乱码（UTF-8/GBK 错码碎片）
=====================================================================
"""


# ---------------------------------------------------------------- 抓取

def _follow(url):
    """站点换了域名的话，把 URL 换到新域名上（见 REDIRECTED）"""
    u = urllib.parse.urlparse(url)
    new = REDIRECTED.get(u.netloc.lower())
    if new:
        return new + (u.path or "/") + (("?" + u.query) if u.query else "")
    return url


def list_chapters(catalog_url, log=print, delay=0.4):
    site = pick_site(catalog_url)
    if not site:
        raise RuntimeError("暂不支持这个站：%s" % catalog_url)
    catalog_url = _follow(catalog_url)
    origin = "%s://%s" % urllib.parse.urlparse(catalog_url)[:2]
    log("站点：%s" % site["name"])
    html = fetch(catalog_url)
    name, author = book_info(html)
    # 【已修 2026-12-14】目录地址以 list.html / index.html 这类"尾页"结尾时
    # （quanben.io 的 /n/xxx/list.html），章节链接是 /n/xxx/1.html，
    # 旧版把整段路径当前缀去找 /n/xxx/list.html/1.html，一个都找不到。
    # 现在依次试：整段路径 -> 去掉尾页 -> 去掉尾页后再去掉一层。
    p = urllib.parse.urlparse(catalog_url).path
    prefixes = [p.rstrip("/")]
    parent = p.rstrip("/").rsplit("/", 1)[0]
    if re.search(r'/[^/]+\.(?:html?|php)$', p, re.I) and not re.search(r'/\d+(?:_\d+)?\.(?:html?|php)$', p, re.I):
        prefixes.append(parent)
    if parent.count("/") >= 1 and parent not in prefixes:
        prefixes.append(parent)
    chapters = []
    prefix = prefixes[0]
    for pf in prefixes:
        chapters = parse_catalog(html, site, pf, origin)
        if chapters:
            prefix = pf
            break
    if not chapters and site is GENERIC:
        # 书籍介绍页不放目录，只有个"章节列表 / 点击阅读"按钮：顺着它跳一次
        for m in re.finditer(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', html, re.S):
            t = strip_tags(m.group(2)).strip()
            if t in ("章节列表", "点击阅读", "目录", "开始阅读", "查看目录", "最新章节"):
                hop = urllib.parse.urljoin(origin + "/", m.group(1))
                if urllib.parse.urlparse(hop).netloc == urllib.parse.urlparse(origin).netloc:
                    log("  介绍页没有目录，顺着「%s」进去：%s" % (t, hop))
                    catalog_url = hop
                    html = fetch(catalog_url)
                    p2 = urllib.parse.urlparse(hop).path
                    prefixes = [p2.rstrip("/")]
                    if re.search(r'/[^/]+\.(?:html?|php)$', p2, re.I):
                        prefixes.append(p2.rstrip("/").rsplit("/", 1)[0])
                    for pf in prefixes:
                        chapters = parse_catalog(html, site, pf, origin)
                        if chapters:
                            prefix = pf
                            break
                break
    page, visited = next_catalog_page(html, site, prefix, origin, catalog_url), {catalog_url}
    while page and page not in visited and len(visited) < 300:
        visited.add(page)
        log("  目录分页：%s" % page)
        h2 = fetch(page)
        chapters += parse_catalog(h2, site, prefix, origin)
        page = next_catalog_page(h2, site, prefix, origin, page)
        time.sleep(delay)
    index, uniq = {}, []
    for it in chapters:
        url, aid, title = it
        if url in index:
            old = uniq[index[url]]
            if old[2] in NAV_TITLES and title not in NAV_TITLES:
                uniq[index[url]] = (url, aid, title)   # 用真标题覆盖"开始阅读"这种按钮字
            continue
        index[url] = len(uniq)
        uniq.append(it)
    uniq.sort(key=lambda x: x[1])          # 章节号递增 = 阅读顺序
    if site is GENERIC and uniq:
        uniq = _fill_sequential(site, origin, uniq, log)
    if not uniq:
        raise RuntimeError("没解析到章节，目录页结构可能变了")
    return site, origin, name, author, uniq


def _fill_sequential(site, origin, uniq, log):
    """目录页只列了"开头几章 + 最新几章"（quanben.io 就这样：1646 章只给 47 条），
    但章节地址是连号 /xxx/1.html、/xxx/2.html……。这里把中间缺的编号补上。
    保险起见先抽 2 个缺的编号去抓一下，确实是正文页（>300 字）才补，否则原样返回。"""
    aids = sorted(x[1] for x in uniq)
    lo, hi = aids[0], aids[-1]
    # 【已修 2026-12-16】先算"缺了几个号"再决定要不要建列表。
    # 梦书中文的章节号是乱序大数字（16458710 ~ 55316568），旧版一上来就
    # [i for i in range(lo, hi+1) ...] 会凭空造 3800 万个整数，卡死好几分钟；
    # 其实跨度一大根本补不了，直接返回就行。
    have = set(aids)
    gap = (hi - lo + 1) - len(have)
    if gap < 10 or gap > 20000:
        return uniq
    missing = [i for i in range(lo, hi + 1) if i not in have]
    sample = re.search(r'^(.*?/)\d+(?:_\d+)?\.html?$', uniq[0][0])
    if not sample:
        return uniq

    def probe_aid(aid):
        u = "%s%d.html" % (sample.group(1), aid)
        try:
            h = fetch(u, timeout=12, retry=1)
            return len(strip_tags(_page_text(h, site))) > 300
        except Exception:
            return False
    ok = sum(probe_aid(missing[i]) for i in (0, len(missing) // 2))
    if ok < 2:
        return uniq
    have = set(aids)
    for aid in missing:
        uniq.append(("%s%d.html" % (sample.group(1), aid), aid, "第%d章" % aid))
    uniq.sort(key=lambda x: x[1])
    if log:
        log("  目录页只列了一部分，按连号补齐了 %d 章（标题抓正文时再取）" % len(missing))
    return uniq


def fetch_one(site, origin, curl, title, delay, clean=True):
    """抓一章（含章内分页），返回 (真标题, 段落列表)

    【2026-12-14 实战经验，别删】min-yuan 的 262.html 和 262_2.html 标题完全
    一样（都是"第262章 柯明庆：我是玩家"），但它们是**同一章的第1页和第2页**，
    不是错页、也不是备份源：262.html 以"二姐你什么时候回来？"收尾，262_2.html
    以"想到这里，柯明庆轻轻叹了口气"开头，正好接上。
    所以遇到 /xxx_2.html 这种 URL，正解是交给下面的章内翻页（next_chapter_page）
    自动拼起来，绝不能用 _2 单独顶替整章 —— 那样会丢掉前一半，看着通顺其实少了
    两千字，比缺章还难发现。
    真正救不回来的情况：270.html 及 270_1/2/3.html 全部吐
    "Cannot acquire reference to $GLOBALS" 的 PHP 报错，这种只能记成缺章。
    """
    texts, page_url, guard = [], curl, 0
    while page_url and guard < 30:
        h = fetch(page_url, timeout=15, retry=2, cache=True)
        if guard == 0 and detect_font_obfuscation(h):
            # 【已接入 2026-12-14】这个检测函数原来写好了但没人调用：字体混淆的站
            # 会走到 looks_garbled 把带私用区字符的正文行整行删掉，最后留下一章
            # 没头没尾的半截话，比直接报错更糟。现在在抓到页面的第一时间就拦。
            raise FontObfuscated("正文被自定义字体混淆，抓下来是乱码")
        if title in NAV_TITLES or re.fullmatch(r'第\d+章', title):   # 占位标题：从页面 h1 取真标题
            for tag in ("h1", "h3", "h2"):
                m = re.search(r'<%s[^>]*>(.*?)</%s>' % (tag, tag), h, re.S)
                if not m:
                    continue
                t = strip_tags(m.group(1)).strip()
                t = re.sub(r'[（(]第\s*\d+\s*页[)）]\s*$', '', t).strip()
                if t and t not in SITE_NAMES and ">" not in t:
                    title = t
                    break
        raw = _page_text(h, site)
        text = strip_tags(raw)
        if guard == 0:
            # 有的站目录标题和正文错位一章，正文第一行才是真标题（形如"第2章外乡人"）。
            # 只有这一行本身就是个短标记时才替换，绝不吞掉带正文的行。
            lines = text.split("\n")
            for idx, ln in enumerate(lines):
                s = ln.strip()
                if not s:
                    continue
                if (len(s) <= 20 and not re.search(r'[，。！？；：、]', s)
                        and re.match(r'^第[零一二三四五六七八九十百千万两0-9]+[章节回]', s)
                        and re.sub(r'\s+', '', s) != re.sub(r'\s+', '', title)):
                    title = s
                    lines[idx] = ""
                break
            text = "\n".join(lines)
        texts.append(text)
        nxt = next_chapter_page(h, origin, page_url)
        page_url = nxt if nxt and nxt != page_url else None
        guard += 1
        if page_url:
            time.sleep(min(delay, 0.15))     # 章内翻页没必要等那么久
    # 章内分页时，上一页末尾那半句要跟下一页开头接上（不然会出现引号不配对的长段）
    full = ""
    for t in texts:
        if full and not re.search(r'[。！？…”』」）】…：:.．!?~～]$', full.rstrip()):
            full = full.rstrip() + t.lstrip()
        else:
            full = (full + "\n" if full else "") + t
    paras = clean_paragraphs(full, title, clean)
    return title, paras


def norm_chapter_title(t):
    """章节名归一化：去掉"第X章/第X节"和空白，方便两个站之间配对"""
    t = re.sub(r'\s+', '', t or "")
    t = re.sub(r'^第[零一二三四五六七八九十百千万两0-9]+[章节回]', '', t)
    return t


def _fingerprint(paras):
    """章节内容指纹：有些站会把同一章放两遍，靠这个发现重复"""
    txt = re.sub(r'\s+', '', "".join(paras))[:1500]
    if len(txt) < 200:
        return None
    return hashlib.md5(txt.encode("utf-8", "ignore")).hexdigest()


_CN_DIG = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
           "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _ch_no(title):
    """标题里的"第X章"是几（中文数字也认），认不出返回 None"""
    m = re.match(r'^\s*第([零〇一二三四五六七八九十百千万两\d]+)[章节回]', title or "")
    if not m:
        return None
    s = m.group(1)
    if s.isdigit():
        return int(s)
    total, num = 0, 0
    for ch in s:
        if ch in _CN_DIG:
            num = _CN_DIG[ch]
        elif ch == "十":
            total += (num or 1) * 10
            num = 0
        elif ch == "百":
            total += (num or 1) * 100
            num = 0
        elif ch == "千":
            total += (num or 1) * 1000
            num = 0
        elif ch == "万":
            total = (total + num) * 10000
            num = 0
    return total + num


def _sub_key(t):
    """副标题比对键：去掉"第X章"、空白和所有标点。
    两个站给同一章的标题标点常不一样（"一神三山，四海七绝！" vs "一神三山 四海七绝"），
    不把标点去掉就配不上。"""
    t = norm_chapter_title(t)
    return re.sub(r'[\s，。、！？；：,.!?;:（）()《》【】“”‘’·…—\-~～]', '', t)


def _fb_lookup(fb_map, title, main_amb=None):
    """在备用站里找同一章。fb_map：_sub_key(副标题) -> [章节,...]（可能是多个）。

    顺序：副标题精确且唯一 -> 互相包含且唯一 -> 前 8 字相同且唯一。
    备用站常把标题截断成固定字数（"…的新游戏 妙" 而不是 "…的新游戏：妙语连珠"），
    所以后两条兜底不能少。

    【坑，2026-12-14】主站目录里可能有两章副标题一样（第七章 和 第八十章 都叫
    "一神三山，四海七绝"）。这种时候只按副标题配，会拿备用站的第七章去补主站的
    第八十章 —— 内容张冠李戴，比缺章更糟。所以：主站里这个副标题有重复时
    （main_amb 里标记了），额外要求"第X章"的章号也必须一样。
    分卷重新编号的书（卷内第一章 = 全书第 N 章）两个站章号不同，但它们的副标题
    不重复，走不到这条额外检查，不受影响。
    """
    k = _sub_key(title)
    if not k:
        return None
    main_amb = main_amb or set()
    num = _ch_no(title)
    need_no = bool(num) and k in main_amb

    def pick(cands):
        uniq = {}
        for c in cands:
            uniq[c[0]] = c
        cands = list(uniq.values())
        if need_no:
            cands = [c for c in cands if _ch_no(c[2]) == num]
        return cands[0] if len(cands) == 1 else None

    r = pick(fb_map.get(k, []))
    if r:
        return r
    r = pick([c for key, cs in fb_map.items() for c in cs if k in key or key in k])
    if r:
        return r
    if len(k) >= 6:
        pre = k[:8]
        r = pick([c for key, cs in fb_map.items() for c in cs if key[:8] == pre])
    return r


def grab(catalog_url, out=None, skip_latest=0, limit=0, start=1, delay=0.4,
         log=print, progress=None, jobs=16, clean=True, fallback_url=None):
    """抓整本。progress(i, total, title, ok, paras) 用来给界面汇报进度。
    jobs = 并发几路同时抓，默认 16，越大越快但太大会被站限流。
    clean = 是否做正文清洗（去广告、统一标点、合并断行）。
    fallback_url = 另一个站同一本书的目录页，主站某章抓不到时自动去那边补。"""
    site, origin, name, author, chapters = list_chapters(catalog_url, log, delay)

    fb_map, fb_site, fb_origin = {}, None, None
    if fallback_url:
        try:
            fb_site, fb_origin, fb_name, _, fb_ch = list_chapters(fallback_url, log, delay)
            # 同一个副标题可能对应多章，所以要存成列表，不能一个键只留一章
            for c in fb_ch:
                k = _sub_key(c[2])
                if k:
                    fb_map.setdefault(k, []).append(c)
            log("备用站《%s》已就绪，可补 %d 章" % (fb_name, sum(len(v) for v in fb_map.values())))
        except Exception as e:
            log("备用站不可用（%s），只抓主站" % e)
            fb_map = {}
    total = len(chapters)
    if skip_latest > 0:
        chapters = chapters[:max(0, total - skip_latest)]
        log("跳过最新 %d 章，实际抓 %d 章" % (skip_latest, len(chapters)))
    if start > 1:
        chapters = chapters[start - 1:]
    if limit > 0:
        chapters = chapters[:limit]
    # 主站目录里副标题重复的（分卷重名/站方标错），配备用站时要连章号一起对
    _cnt = {}
    for c in chapters:
        k = _sub_key(c[2])
        if k:
            _cnt[k] = _cnt.get(k, 0) + 1
    main_amb = {k for k, v in _cnt.items() if v > 1}
    log("《%s》 作者：%s" % (name, author))
    log("目录共 %d 章，本次要抓 %d 章" % (total, len(chapters)))

    out = out or os.path.join(os.getcwd(), "%s.txt" % safe_name(name))
    if os.path.isdir(out):
        out = os.path.join(out, "%s.txt" % safe_name(name))
    prog = out + ".progress"
    fp_path = out + ".fp"
    done = set()
    fps = set()
    resume = os.path.exists(out) and os.path.exists(prog)
    if resume:
        try:
            done = set(json.load(open(prog, encoding="utf-8")))
            log("检测到上次进度，已完成 %d 章，接着抓" % len(done))
        except Exception:
            done, resume = set(), False
        try:
            fps = set(json.load(open(fp_path, encoding="utf-8")))
        except Exception:
            fps = set()

    f = open(out, "a" if resume else "w", encoding="utf-8-sig", newline="\n")
    if not resume:
        f.write("《%s》\n作者：%s\n来源：%s\n抓取时间：%s\n共 %d 章\n\n"
                % (name, author, catalog_url,
                   datetime.now().strftime("%Y-%m-%d %H:%M"), total))

    all_n = len(chapters)
    pending = []
    for i, c in enumerate(chapters, 1):
        if c[0] in done:
            if progress:
                progress(i, all_n, c[2], True, -1)
        else:
            pending.append((i, c))

    ok = fail = dup = 0
    jobs = max(1, int(jobs))
    if pending:
        log("并发 %d 路，待抓 %d 章" % (jobs, len(pending)))
    failed_ch = []        # 抓不到正文的章，最后统一留空位，保证章节号不断档
    failed_url = {}       # 序号 -> (章节地址, 标题)，给"失败章低并发补抓"用
    dup_ch = []           # 和别章内容一模一样的章，也要留空位
    fp_title = {}         # 内容指纹 -> 首次出现的章标题

    # 进度文件原来每抓一章就整体排序重写一次（1000 章 = 1000 次排 1000 个 URL），
    # 是长书的主要耗时之一。改成攒够 20 章或隔 3 秒才落盘一次。
    _save_at = [time.time()]
    _dirty = [0]

    def _save_progress(force=False):
        _dirty[0] += 1
        if not force and _dirty[0] < 20 and time.time() - _save_at[0] < 3.0:
            return
        try:
            f.flush()
            _dump_json(prog, list(done))
            if fps:
                _dump_json(fp_path, list(fps))
            _dirty[0] = 0
            _save_at[0] = time.time()
        except Exception:
            pass

    ex = ThreadPoolExecutor(max_workers=jobs)
    blocked = False
    try:
        step = jobs * 2
        b = 0
        while b < len(pending):
            batch = pending[b:b + step]
            b += len(batch)
            futs = [ex.submit(fetch_one, site, origin, c[0], c[2], delay, clean)
                    for _, c in batch]
            batch_err, blocked, font_hit = 0, False, False
            for (i, (curl, aid, title)), fut in zip(batch, futs):
                err = ""
                try:
                    real_title, paras = fut.result()
                except Blocked as e:
                    batch_err += 1
                    blocked = True
                    if isinstance(e, FontObfuscated):
                        font_hit = True
                    fail += 1
                    log("[%d/%d] %s —— %s" % (i, all_n, title[:30], e))
                    if progress:
                        progress(i, all_n, title, False, 0)
                    continue
                except Exception as e:
                    # 【已修 2026-12-14】主站这一章请求出错（超时/404/解析失败）时，
                    # 旧版直接 continue：既不去备用站补，也不留空位，这章就悄悄没了。
                    # 现在和"空壳章"走同一条路：备用站补 → 补不上留空位。
                    batch_err += 1
                    err = str(e)
                    real_title, paras = title, []
                if is_junk(paras):
                    # 主站这一章是空壳，试试备用站
                    cand = _fb_lookup(fb_map, real_title, main_amb) if fb_map else None
                    if cand:
                        try:
                            t2, p2 = fetch_one(fb_site, fb_origin, cand[0], cand[2],
                                               delay, clean)
                            if is_junk_fb(p2):
                                log("  ↳ 备用站第 %d 章的内容是拼凑货，不要" % i)
                            else:
                                log("  ↳ 第 %d 章主站是空壳，已从备用站补上" % i)
                                real_title, paras = t2, p2
                        except Exception as e:
                            log("  ↳ 备用站补第 %d 章失败：%s" % (i, e))
                if is_junk(paras):
                    why = ("主站请求出错（%s）" % err[:40]) if err else "没有正文（转码中/空页）"
                    log("[%d/%d] %s —— %s，先留空位，以后重跑会补抓"
                        % (i, all_n, real_title[:30], why))
                    fail += 1
                    failed_ch.append((i, clean_title(polish_line(real_title)
                                                     if clean else real_title)))
                    failed_url[i] = (curl, real_title)
                    if progress:
                        progress(i, all_n, real_title, False, 0)
                    continue
                fp = _fingerprint(paras)
                if fp and fp in fps:
                    # 【已修 2026-12-14】旧版直接 continue，这一章在成书里彻底消失，
                    # 章节号凭空断一档（实测 min-yuan 的第262章页面返回的是第261章的
                    # 正文——站方错页，这一章就这么没了）。现在照样记空位，章号不断档。
                    # 【已修 2026-12-16】旧版这里还写了 done.add(curl) 把它记成"已完成"，
                    # 结果重跑时直接跳过 —— 站点哪天把错页改好了，也永远补不回来。
                    # 现在不记 done：每次重跑都会再试，补上真内容后 resort_file 按
                    # "段落多的胜"自动顶掉占位。
                    who = fp_title.get(fp, "")
                    log("[%d/%d] %s —— 和「%s」内容一模一样（站方错页），保留章号留空位"
                        % (i, all_n, real_title[:30], who[:20]))
                    dup += 1
                    dup_ch.append((i, clean_title(polish_line(real_title)
                                                  if clean else real_title), who))
                    if progress:
                        progress(i, all_n, real_title, False, 0)
                    continue
                if fp:
                    fps.add(fp)
                    fp_title[fp] = real_title
                head = polish_line(real_title) if clean else real_title
                head = clean_title(head)
                f.write("\n\n%s\n\n" % head)
                for p in paras:
                    f.write("%s\n" % p)      # 顶格写，不要全角缩进（阅读器自己会缩，留白更干净）
                done.add(curl)
                _save_progress()
                ok += 1
                log("[%d/%d] %s (%d 段)" % (i, all_n, real_title[:30], len(paras)))
                if progress:
                    progress(i, all_n, real_title, True, len(paras))
            if blocked:
                if font_hit:
                    log("这个站用自定义字体把正文里的字换掉了：浏览器里看着正常，"
                        "抓下来是乱码。整站都不能用，换 --find 里的下一个站重抓。")
                else:
                    log("站点开始封爬虫了，先停在这里。进度已保存，"
                        "等 10~30 分钟后用 --jobs 4 重跑同一条命令就能接着抓。")
                break
            if batch_err >= max(3, len(batch) // 2) and jobs > 2:
                jobs = max(2, jobs // 2)
                delay = min(2.0, delay * 2)
                step = jobs * 2
                log("这一批失败 %d/%d，站点可能在限流，自动降到 %d 路、间隔 %.1f 秒"
                    % (batch_err, len(batch), jobs, delay))
                ex.shutdown(wait=True)
                ex = ThreadPoolExecutor(max_workers=jobs)
            _save_progress(force=True)
            time.sleep(delay)
    except KeyboardInterrupt:
        log("中断了，进度已保存，重跑同一个命令会接着抓。")
    finally:
        try:
            _save_progress(force=True)
        except Exception:
            pass
        ex.shutdown(wait=True)
        f.close()

    size = os.path.getsize(out) / 1024.0
    log("完成：成功 %d 章，失败 %d 章%s"
        % (ok, fail, ("，重复跳过 %d 章" % dup) if dup else ""))
    log("文件：%s (%.0f KB)" % (out, size))

    # 【新增 2026-12-14】失败章自动补抓：高并发被站点限流时（实测 24 路会有 30 多章
    # 超时），第一遍抓完后自动改用 4 路、间隔拉长，把失败的章再抓一遍，
    # 不用你手动重跑。站点已经明确在封爬虫（blocked）时不去硬碰。
    retried_ok = 0
    if failed_ch and not blocked:
        log("再用 4 路低并发补抓 %d 个失败章……" % len(failed_ch))
        time.sleep(2)
        try:
            with open(out, "a", encoding="utf-8-sig", newline="\n") as fa:
                with ThreadPoolExecutor(max_workers=4) as ex2:
                    futs = {i: ex2.submit(fetch_one, site, origin, u, t, 0.6, clean)
                            for i, (u, t) in failed_url.items()}
                    still = []
                    for i, ttl in failed_ch:
                        fut = futs.get(i)
                        paras, t2, bad = [], ttl, "没正文"
                        try:
                            if fut is None:
                                raise RuntimeError("没有地址")
                            t2, paras = fut.result()
                            if is_junk(paras):
                                raise RuntimeError("没正文")
                        except Exception as e:
                            bad = str(e)[:40]
                        if paras and not is_junk(paras):
                            fp = _fingerprint(paras)
                            if not (fp and fp in fps):
                                if fp:
                                    fps.add(fp)
                                head = clean_title(polish_line(t2) if clean else t2)
                                fa.write("\n\n%s\n\n" % head)
                                for p in paras:
                                    fa.write("%s\n" % p)
                                done.add(failed_url[i][0])
                                ok += 1
                                fail -= 1
                                retried_ok += 1
                                log("  ↳ 补上了第 %d 章：%s" % (i, t2[:30]))
                                continue
                        still.append((i, ttl))
                    failed_ch = still
        except Exception as e:
            log("补抓出错（不影响已抓内容）：%s" % e)
        try:
            _dump_json(prog, list(done))
            _dump_json(fp_path, list(fps))
        except Exception:
            pass
        if failed_ch:
            log("补抓后仍有 %d 章没正文（源站本身没有），留空位。" % len(failed_ch))

    # 【新增 2026-12-14】抓到一半、抓不到的章留一个明确空位，别让章节号凭空断掉，
    # 也别让读者以为丢章。下次重跑同一条命令会把这个空位替换成真内容。
    if failed_ch:
        try:
            with open(out, "a", encoding="utf-8-sig", newline="\n") as fa:
                for i, ttl in sorted(failed_ch):
                    fa.write("\n\n%s\n\n（本章正文源站暂缺，下次重跑同一命令会自动补齐。）\n" % ttl)
            log("有 %d 章暂时没正文，已留空位：%s"
                % (len(failed_ch), "、".join(t[:12] for _, t in failed_ch[:6]))
                + ("……" if len(failed_ch) > 6 else ""))
        except Exception as e:
            log("留空位失败：%s" % e)

    # 站方错页（某章返回的其实是别章正文）的章，同样留空位，别让章号断档
    if dup_ch:
        try:
            with open(out, "a", encoding="utf-8-sig", newline="\n") as fa:
                for i, ttl, who in sorted(dup_ch):
                    fa.write("\n\n%s\n\n（本章源站给的内容与「%s」完全相同，疑似站方错页；"
                             "章号已保留，等源站修正后重跑同一命令即可补齐。）\n"
                             % (ttl, who[:24] if who else "别的章"))
            log("有 %d 章站点错页，已留空位：%s"
                % (len(dup_ch), "、".join(t[:12] for _, t, _w in dup_ch[:6]))
                + ("……" if len(dup_ch) > 6 else ""))
        except Exception as e:
            log("留错页空位失败：%s" % e)

    # 【已修 2026-12-14】续抓时补上的章节是 append 到文件末尾的，顺序会乱。
    # 只要有新抓进来的章，就按目录顺序重排一次（同时干掉重复条目）。
    if ok > 0 and (resume or failed_ch or dup_ch or retried_ok):
        try:
            n_fix = resort_file(out, chapters)
            if n_fix:
                log("已按目录顺序重排（修正 %d 章的位置）" % n_fix)
        except Exception as e:
            log("重排失败（不影响内容，只是顺序可能乱）：%s" % e)

    # 顺手报一下"明显比别人短"的章：要么是残章，要么是备用站给的半截
    try:
        body = _parse_txt(open(out, encoding="utf-8-sig").read())
        lens = sorted(len(ps) for _, ps in body if len(ps) > 5)
        if lens:
            med = lens[len(lens) // 2]
            short = [(t, len(ps)) for t, ps in body if len(ps) <= max(6, med * 0.25)]
            if short:
                log("提示：%d 章明显偏短（中位数 %d 段），可能残缺：%s"
                    % (len(short), med,
                       "、".join("%s(%d段)" % (t[:12], n) for t, n in short[:5])))
    except Exception:
        pass
    return out


def _title_key(t):
    """章节标题的比对键。

    【坑，2026-12-14 实测】这里**必须保留"第X章"编号**。原来用
    norm_chapter_title 把"第X章"削掉，结果小原这本书里有两章副标题撞车
    （第七章 一神三山，四海七绝！ / 第八十章 一神三山，四海七绝！ ——
    站里把第七章的标题错安到第八十章上），两章被当成同一章合并，
    138 段那章顶掉了 76 段的真第七章，直接被吞。
    保留编号后两章就是两个键，各归各位。
    噪声方括号（【求追读】这类）要摘掉，否则跟洗过的正文标题对不上。
    """
    t = re.sub(r'[（(]\s*第\s*\d+\s*页\s*[)）]', '', t or "")
    t = re.sub(r'【[^】]{0,30}】', '', t)
    t = re.sub(r'[（(](求|月票|订阅|推荐|首订|均订|打赏)[^）)]{0,20}[)）]', '', t)
    t = t.replace("免费", "").replace("App", "")
    t = re.sub(r'\s+', '', t)
    return re.sub(r'[，。、！？；：,.!?;:《》“”‘’·…—\-~～]', '', t)


def _match_index(key, pool):
    """在目录标题池里给某个标题找位置：精确 -> 互相包含 -> 前 8 字相同"""
    if not key:
        return None
    if key in pool:
        return pool[key][0]
    cand = [v for k, v in pool.items() if key in k or k in key]
    if len(cand) == 1:
        return cand[0][0]
    if len(key) >= 6:
        c2 = [v for k, v in pool.items() if k[:8] == key[:8]]
        if len(c2) == 1:
            return c2[0][0]
    return None


def resort_file(path, cat_chapters):
    """把 TXT 里的章节按目录顺序排回去，并合并重复标题。
    返回修正了多少章的位置（0 = 本来就是对的）。
    cat_chapters 是 list_chapters() 给的 [(url, aid, title), ...]。"""
    if not os.path.exists(path):
        return 0
    text = open(path, encoding="utf-8-sig").read()
    body = _parse_txt(text)
    head = ""
    first = re.split(r'\n\s*\n', text, maxsplit=1)[0].strip()
    if first.startswith("《") or first.startswith("书名"):
        head = first

    pool = {}
    for i, c in enumerate(cat_chapters):
        k = _title_key(c[2])
        if k and k not in pool:
            pool[k] = (i, c[2])

    # 同标题只留段落最多的那份（备用站补的常比主站短或长）
    best = {}
    for t, ps in body:
        k = _title_key(t) or re.sub(r'\s+', '', t or "")
        if not k:
            k = "?%d" % id(ps)          # 标题实在没法用的，单独留着，别丢
        if k not in best or len(ps) > len(best[k][1]):
            best[k] = (t, ps)

    order, extra = [], []
    for k, (t, ps) in best.items():
        i = _match_index(k, pool)
        if i is None:
            extra.append((999999, k, t, ps))
        else:
            order.append((i, k, pool[k][1] if k in pool else t, ps))   # 用目录里的标题
    order.sort(key=lambda x: x[0])
    # 对不上目录的（番外/上架感言之类）按原顺序放到最后
    extra.sort(key=lambda x: x[0])

    new = []
    if head:
        new.append(head + "\n")
    for _, k, t, ps in order + extra:
        new.append("\n\n%s\n\n" % t + "".join("%s\n" % p for p in ps))
    newtext = "".join(new)

    # 数一下原来有多少章的位置是乱的（拿不准的先按 999999 算，不计入）
    old_idx = []
    for t, _ in body:
        k = _title_key(t)
        i = _match_index(k, pool) if k else None
        if i is not None:
            old_idx.append(i)
    moved = sum(1 for a, b in zip(old_idx, sorted(old_idx)) if a != b)
    if moved or newtext != text:
        os.replace(path, path + ".unsorted")
        with open(path, "w", encoding="utf-8-sig", newline="\n") as f:
            f.write(newtext)
        try:
            os.remove(path + ".unsorted")
        except Exception:
            pass
    return moved


# ---------------------------------------------------------------- 跟起点原文对照
# 【为什么有这段 2026-12-14】
# 用户最在意的不是"章节多"，是"正文跟原文一不一样"。光看错字看不出来（这些站
# 有时候不是换字，是把整句润色改写），唯一靠得住的办法是拿起点官方免费章逐段比。
# 关键几条：
#   1. www.qidian.com 的章节页会被腾讯云 WAF 拦，**只有 m.qidian.com 能抓**
#   2. 起点手机版不把正文放 HTML 里，而是塞在页面 JSON 里，段落用 \u003cp> 分隔
#   3. 目录页 https://m.qidian.com/book/<书号>/catalog/ 能一次拿到全部章节 ID，
#      免费章后面带"免费"标记；但目录的"免费"是 App 限免，网页端只有 80 来字试读
#   4. 所以只比"网页端能读到全文"的章（正文 > 500 字），一般就是前 70~80 章
#   5. 比的指标用"起点每个段落是否原样出现在我们的文件里"，比单字 diff 靠谱
#      （单字 diff 会被断句差异带跑偏，报出一堆假替换）

_QD_DROP = re.compile(r'[\s，。！？、；：“”‘’《》…—\-（）()·,.!?;:\[\]【】]')
QD_BASE = "https://m.qidian.com"      # www.qidian.com 章节页会被 WAF 拦，只能走手机版


def _qd_norm(s):
    return _QD_DROP.sub('', s)


def qd_catalog(book_id):
    """起点手机版目录：[(章节ID, 标题), ...]"""
    h = fetch("%s/book/%s/catalog/" % (QD_BASE, book_id))
    seg = re.findall(
        r'<a[^>]*class="_chapterItem_[^"]*"[^>]*href="//m\.qidian\.com/chapter/%s/(\d+)/"[^>]*>(.*?)</a>'
        % book_id, h, re.S)
    out = []
    for cid, body in seg:
        t = re.sub(r'<[^>]+>', '', body)
        t = t.replace("App免费", "").replace("免费", "")
        t = re.sub(r'\s+', ' ', t).strip()
        out.append((cid, t))
    return out


def qd_chapter(book_id, cid):
    """起点手机版一章的正文段落；拿不到全文就返回 []"""
    h = fetch("%s/chapter/%s/%s/" % (QD_BASE, book_id, cid))
    a = h.find("\\u003cp>")
    if a < 0:
        return []
    end = h.find('","multiModal"', a)
    if end < 0:
        end = h.find('","', a)
    blob = h[h.rfind('"', 0, a) + 1:end]
    blob = (blob.replace("\\u003cp>", "\n").replace("\\u003c", "<")
            .replace("\\u003e", ">").replace('\\"', '"').replace("\\u0026", "&"))
    blob = re.sub(r'<[^>]+>', '', blob)
    return [x.strip().replace("\u3000", "") for x in blob.split("\n") if x.strip()]


def vs_qidian(txt_path, book_id, count=12, log=print):
    """拿起点官方免费章逐段核对成书，给出"是不是原文"的结论。"""
    import difflib
    body = _parse_txt(open(txt_path, encoding="utf-8-sig").read())
    try:
        cat = qd_catalog(book_id)
    except Exception as e:
        log("起点目录抓不到：%s" % e)
        return
    log("起点目录：%d 章（只有网页端能读全文的章才比得上，后面的只有 80 来字试读）"
        % len(cat))
    pool = {}
    for i, (cid, t) in enumerate(cat):
        k = _title_key(t)
        if k and k not in pool:
            pool[k] = (i, cid, t)

    rows, skipped = [], 0
    for idx, (t, ps) in enumerate(body):
        if len(rows) >= count:
            break
        c = pool.get(_title_key(t))
        if not c:
            continue
        i, cid, ot = c
        off = qd_chapter(book_id, cid)
        n_off = len(_qd_norm("".join(off)))
        if n_off < 500:          # 试读/VIP 章，比不了
            skipped += 1
            continue
        ours = "".join(ps)
        blob = _qd_norm(ours)
        hit = sum(1 for p in off if _qd_norm(p) and _qd_norm(p) in blob)
        ratio = difflib.SequenceMatcher(None, _qd_norm("".join(off)), blob).ratio()
        n_sub = 0
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
                None, _qd_norm("".join(off)), blob).get_opcodes():
            if tag == "replace":
                n_sub += max(i2 - i1, j2 - j1)
        rows.append(dict(idx=idx, title=t, paras=len(off), n_ours=len(ps),
                         hit=hit, ratio=ratio, sub=n_sub))
        log("第 %-4d 章 起点 %3d 段 / 本站 %3d 段 | 原样命中 %3d%% | 逐字一致 %5.1f%% | 差 %d 字"
            % (idx + 1, len(off), len(ps), round(100.0 * hit / len(off)),
               ratio * 100, n_sub))

    if not rows:
        log("没比成：这本书起点网页端没有能读全文的章（或书名对不上）")
        return None
    log("")
    log("共比了 %d 章%s。" % (len(rows),
        ("（另有 %d 章起点只给试读，跳过）" % skipped) if skipped else ""))
    log("结论：" + _vs_verdict(rows))
    return rows


def _vs_verdict(rows):
    tot_p = sum(r["paras"] for r in rows)
    tot_hit = sum(r["hit"] for r in rows)
    pct = 100.0 * tot_hit / max(1, tot_p)
    if pct >= 92:
        tail = "基本是原文，可以放心用；剩下的差异是这站把个别句子润色得更长。"
    elif pct >= 75:
        tail = "大体是原文，但有成片句子被改写过，在意原文的话建议换站重抓。"
    else:
        tail = "改写幅度很大（疑似伪原创），这个站别用。"
    return ("起点 %d 段里有 %d 段（%.1f%%）在我们的文件里逐字出现。%s"
            % (tot_p, tot_hit, pct, tail))


def qd_book_info(book_id):
    """起点手机版书页 -> (书名, 作者)"""
    h = fetch("%s/book/%s/" % (QD_BASE, book_id))
    m = re.search(r"<h1[^>]*>(.*?)</h1>", h, re.S)
    title = re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else ""
    if not title:
        m = re.search(r'"bookName":"([^"]+)"', h)
        title = m.group(1) if m else ""
    m = re.search(r'"authorName":"([^"]+)"', h)
    author = m.group(1) if m else ""
    if not title:
        raise RuntimeError("起点书页没解析到书名（书号 %s）" % book_id)
    return title, author


def from_qidian(book_id, out="", skip_latest=0, delay=0.4, jobs=16, clean=True, log=print):
    """用户直接给了起点书的链接：认出书名作者 -> 找源 -> 抓 -> 拿起点原文核对。
    用户习惯是"在起点看上架前的免费章，再下整本 TXT"，所以起点链接就是最自然的入口：
    书名不用再手敲，核对用的书号也现成。"""
    title, author = qd_book_info(book_id)
    log("起点：《%s》  作者：%s" % (title, author))
    res = find_sources(title, log=log)
    if not res:
        log("候选站里都没有《%s》。" % title)
        log("可以自己找一个能打开的站的目录页 URL，直接丢给脚本试抓；"
            "抓完用 --vs-qidian \"文件\" --qidian-book %s 核对。" % book_id)
        return None
    log("找到 %d 个书源：" % len(res))
    for base, t, url, n in res:
        log("  %-26s %5d 章  %s" % (base, n, url))
    main = res[0]
    fb = res[1] if len(res) > 1 else None
    out = out or os.path.join(os.getcwd(), "%s.txt" % safe_name(title))
    grab(main[2], out=out, skip_latest=skip_latest, delay=delay, jobs=jobs,
         clean=clean, fallback_url=(fb[2] if fb else None))
    log("")
    log("==== 拿起点免费章核对这本是不是原文 ====")
    vs_qidian(out, book_id, log=log)
    return out


# ---------------------------------------------------------------- 图形界面

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<title>小说抓 TXT</title><style>
body{font-family:system-ui,"Microsoft YaHei";max-width:760px;margin:24px auto;padding:0 16px;background:#f6f7f9}
h1{font-size:20px} .row{display:flex;gap:8px;margin:10px 0}
select,input,button{font-size:15px;padding:8px 10px;border:1px solid #ccc;border-radius:6px}
input{flex:1} button{background:#2f6fed;color:#fff;border:0;cursor:pointer}
button.sec{background:#e8eaee;color:#222}
.item{background:#fff;border:1px solid #e3e5e8;border-radius:8px;padding:10px 12px;margin:8px 0;display:flex;justify-content:space-between;align-items:center;gap:10px}
.item b{font-size:15px} .muted{color:#888;font-size:13px}
#log{background:#1e1e1e;color:#d6d6d6;padding:12px;border-radius:8px;height:220px;overflow:auto;font-size:13px;white-space:pre-wrap}
.bar{height:8px;background:#e3e5e8;border-radius:4px;overflow:hidden} .bar>i{display:block;height:100%;background:#2f6fed;width:0}
a.dl{display:inline-block;margin-top:10px;background:#18a058;color:#fff;padding:8px 14px;border-radius:6px;text-decoration:none}
</style></head><body>
<h1>小说抓成 TXT</h1>
<div class="row">
  <select id="site"></select>
  <input id="kw" placeholder="输入书名或作者，回车搜索">
  <button onclick="doSearch()">搜索</button>
</div>
<div class="row">
  <input id="url" placeholder="或者直接粘贴目录页 URL">
  <button class="sec" onclick="startGrab(document.getElementById('url').value)">直接抓</button>
</div>
<div class="row">
  <label class="muted">跳过最新 <input id="skip" type="number" value="0" style="width:70px;flex:none"> 章（防盗章用）</label>
  <label class="muted">只抓前 <input id="limit" type="number" value="0" style="width:70px;flex:none"> 章（0=全部）</label>
</div>
<div id="res"></div>
<div id="job" style="display:none">
  <div class="bar"><i id="bar"></i></div>
  <div class="muted" id="stat" style="margin:6px 0"></div>
  <div id="log"></div>
  <div id="dl"></div>
</div>
<script>
async function api(p,o){const r=await fetch(p,o);return r.json()}
async function init(){const s=await api('/api/sites');const sel=document.getElementById('site');
 sel.innerHTML=s.map(x=>`<option value="${x.key}">${x.name}</option>`).join('')}
async function doSearch(){const kw=document.getElementById('kw').value.trim();if(!kw)return;
 const site=document.getElementById('site').value;document.getElementById('res').innerHTML='<div class="muted">搜索中…</div>';
 try{const r=await api('/api/search?site='+site+'&kw='+encodeURIComponent(kw));
  if(!r.items.length){document.getElementById('res').innerHTML='<div class="muted">没搜到</div>';return}
  document.getElementById('res').innerHTML=r.items.map(x=>
   `<div class="item"><div><b>${x.title}</b><div class="muted">${x.author||''} · ${x.url}</div></div>
    <button onclick="startGrab('${x.url}')">抓成 TXT</button></div>`).join('')
 }catch(e){document.getElementById('res').innerHTML='<div class="muted">出错：'+e+'</div>'}}
async function startGrab(url){if(!url)return;
 const skip=+document.getElementById('skip').value||0,limit=+document.getElementById('limit').value||0;
 const r=await api('/api/grab',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({url:url,skip:skip,limit:limit})});
 if(r.error){alert(r.error);return}
 document.getElementById('job').style.display='block';document.getElementById('dl').innerHTML='';
 poll(r.job)}
async function poll(job){const r=await api('/api/progress?job='+job);
 document.getElementById('log').textContent=r.log.join('\\n');
 const el=document.getElementById('log');el.scrollTop=el.scrollHeight;
 const pct=r.total?Math.round(r.done/r.total*100):0;
 document.getElementById('bar').style.width=pct+'%';
 document.getElementById('stat').textContent=r.total?(r.done+'/'+r.total+' 章 · '+pct+'%'):'准备中…';
 if(r.finished){document.getElementById('dl').innerHTML='<a class="dl" href="/download?job='+job+'">下载 TXT</a>';return}
 setTimeout(()=>poll(job),800)}
document.getElementById('kw').addEventListener('keydown',e=>{if(e.key==='Enter')doSearch()});
init()
</script></body></html>"""

JOBS = {}


def serve(port=8765):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    here = os.path.dirname(os.path.abspath(__file__))

    def run_job(jid, url, skip, limit, jobs=16):
        job = JOBS[jid]
        try:
            outdir = os.path.join(here, "抓取结果")
            os.makedirs(outdir, exist_ok=True)
            out = grab(url, out=outdir,
                       skip_latest=skip, limit=limit, delay=0.4, jobs=jobs,
                       log=lambda s: job["log"].append(s),
                       progress=lambda i, t, title, ok, n: job.update(done=i, total=t))
            job["file"] = out
        except Exception as e:
            job["log"].append("出错：%s" % e)
        finally:
            job["finished"] = True

    class H(BaseHTTPRequestHandler):
        def _json(self, obj):
            b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def log_message(self, *a):
            pass

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            if u.path == "/":
                b = PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            elif u.path == "/api/sites":
                self._json([{"key": s["key"], "name": s["name"]} for s in SITES])
            elif u.path == "/api/search":
                site = site_by_key(q.get("site", [""])[0])
                kw = q.get("kw", [""])[0]
                if not site or not kw:
                    return self._json({"items": []})
                try:
                    items = [{"title": t, "url": u2, "author": a}
                             for t, u2, a in search(site, kw)]
                except Exception as e:
                    return self._json({"items": [], "error": str(e)})
                self._json({"items": items})
            elif u.path == "/api/progress":
                job = JOBS.get(q.get("job", [""])[0])
                if not job:
                    return self._json({"log": ["任务不存在"], "finished": True})
                self._json({"log": job["log"][-200:], "done": job["done"],
                            "total": job["total"], "finished": job["finished"]})
            elif u.path == "/download":
                job = JOBS.get(q.get("job", [""])[0])
                if not job or not job.get("file") or not os.path.exists(job["file"]):
                    self.send_error(404, "no file")
                    return
                data = open(job["file"], "rb").read()
                fname = urllib.parse.quote(os.path.basename(job["file"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Disposition",
                                 "attachment; filename*=UTF-8''%s" % fname)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404)

        def do_POST(self):
            u = urllib.parse.urlparse(self.path)
            if u.path != "/api/grab":
                return self.send_error(404)
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            url = (body.get("url") or "").strip()
            if not pick_site(url):
                return self._json({"error": "暂不支持这个站，或 URL 不是目录页"})
            jid = str(int(time.time() * 1000))
            JOBS[jid] = {"log": ["开始：%s" % url], "done": 0, "total": 0,
                         "finished": False, "file": ""}
            threading.Thread(target=run_job,
                             args=(jid, url, int(body.get("skip") or 0),
                                   int(body.get("limit") or 0),
                                   int(body.get("jobs") or 16)),
                             daemon=True).start()
            self._json({"job": jid})

    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    print("图形界面已启动： http://127.0.0.1:%d" % port)
    print("TXT 会保存到：%s" % here)
    print("按 Ctrl + C 退出")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")


# ---------------------------------------------------------------- 入口

def main():
    try:
        _main()
    except Blocked as e:
        print("\n✗ 被站点挡住了：%s" % e)
        print("处理办法：")
        print("  1) 等 10~30 分钟，重跑同一条命令（进度已保存，会自动续抓）")
        print("  2) 降低并发：加 --jobs 4")
        print("  3) 换另一个站：--search 书名 --site minyuan（或 bqquge）")
    except KeyboardInterrupt:
        print("\n已中断，进度已保存。")


def _main():
    ap = argparse.ArgumentParser(description="搜书 / 抓整本小说成 TXT")
    ap.add_argument("url", nargs="?", default="",
                    help="目录页 URL；也可以直接粘起点书的链接（m.qidian.com/book/书号/），"
                         "会自动认书名、找源、抓完再对照起点")
    ap.add_argument("--search", default="", help="搜索书名")
    ap.add_argument("--site", default="bqquge", help="搜索用哪个站：bqquge / minyuan")
    ap.add_argument("--serve", action="store_true", help="启动图形界面")
    ap.add_argument("--port", type=int, default=8765, help="图形界面端口")
    ap.add_argument("--guide", action="store_true", help="打印给 AI 助手的完整执行手册")
    ap.add_argument("--check", default="", help="抓之前体检：章节数 + 最新章节能不能用")
    ap.add_argument("--verify", default="", help="体检已经抓好的 TXT：找空章节/投毒章节")
    ap.add_argument("--strip", action="store_true", help="配合 --verify：另存一份去掉可疑章节的干净版")
    ap.add_argument("--repolish", default="",
                    help="把已经存在的 TXT 重新清洗一遍（换过清洗规则后用，不用重新抓）")
    ap.add_argument("--find", default="", help="内置站都搜不到时，自动去候选站里找这本书")
    ap.add_argument("--no-clean", action="store_true", help="关掉正文清洗（默认开启）")
    ap.add_argument("--raw-titles", action="store_true",
                    help="章节标题原样保留（默认会删掉标题里的 求月票/月票加更/感谢盟主 这类括号）")
    ap.add_argument("--no-cache", action="store_true",
                    help="不用本地页面缓存（默认缓存章节页，重试/续抓时零网络）")
    ap.add_argument("--no-fix-typos", action="store_true",
                    help="关掉伪原创错词修复（默认会把 所没->所有 这类盗版站改写的词还原）")
    ap.add_argument("--clear-cache", action="store_true", help="清空 .xs_cache 缓存目录")
    ap.add_argument("--resort", default="",
                    help="把已经抓好的 TXT 按目录顺序重排（续抓补章后顺序乱了用这个）")
    ap.add_argument("--resort-by", default="", help="配合 --resort：这本书的目录页 URL")
    ap.add_argument("--vs-qidian", default="",
                    help="拿起点官方免费章逐段核对这个 TXT，判断是原文还是被改写")
    ap.add_argument("--qidian-book", default="",
                    help="配合 --vs-qidian：起点书号，就是 m.qidian.com/book/<书号>/ 里那串数字")
    ap.add_argument("--dots", default="", choices=["keep", "cn"],
                    help="连续英文点怎么处理：keep=原样保留作者的 .... （默认，和起点一致）；"
                         "cn=统一转成中文省略号 ……")
    ap.add_argument("--fallback", default="",
                    help="另一个站同一本书的目录页，主站某章是空壳时自动去那边补")
    ap.add_argument("--parts", type=int, default=1,
                    help="把全书切成 N 个文件分段抓，比如 --parts 4")
    ap.add_argument("--skip-latest", type=int, default=0)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--start", type=int, default=1)
    ap.add_argument("--out", default="")
    ap.add_argument("--delay", type=float, default=0.4)
    ap.add_argument("--jobs", type=int, default=16,
                    help="并发几路同时抓，默认 16（实测 916 章约 72 秒）；"
                         "不要超过 20：实测 24 路会被站点限流，反而更慢更易失败。"
                         "被限流导致失败的章，脚本会自动改 4 路补抓一遍")
    ap.add_argument("--extra-source", action="append", default=[],
                    help="--find 时额外加一个候选站（可重复写多个），"
                         "例：--extra-source https://www.xxx.com")
    a = ap.parse_args()

    global DOTS_MODE, RAW_TITLES, CACHE_ON, FIX_TYPOS
    if a.dots:
        DOTS_MODE = a.dots
    if a.raw_titles:
        RAW_TITLES = True
    if a.no_cache:
        CACHE_ON = False
    if a.no_fix_typos:
        FIX_TYPOS = False
    if a.clear_cache:
        n = 0
        for root, _, files in os.walk(CACHE_DIR):
            for fn in files:
                try:
                    os.remove(os.path.join(root, fn))
                    n += 1
                except Exception:
                    pass
        print("已清空缓存：%d 个文件（%s）" % (n, CACHE_DIR))
        return

    if a.serve:
        return serve(a.port)

    if a.guide:
        print(AI_GUIDE)
        return

    if a.check:
        return probe(a.check)

    if a.verify:
        if not os.path.exists(a.verify):
            print("文件不存在：%s" % a.verify)
            return
        return verify_txt(a.verify, strip=a.strip)

    if a.repolish:
        if not os.path.exists(a.repolish):
            print("文件不存在：%s" % a.repolish)
            return
        return repolish_file(a.repolish)

    if a.resort:
        if not os.path.exists(a.resort):
            print("文件不存在：%s" % a.resort)
            return
        if not a.resort_by:
            print("还要给 --resort-by <目录页URL>，不然不知道正确顺序")
            return
        _, _, _, _, chs = list_chapters(a.resort_by, log=print, delay=0)
        n = resort_file(a.resort, chs)
        print("重排完成：修正 %d 章的位置 -> %s" % (n, a.resort))
        return

    if a.vs_qidian:
        if not os.path.exists(a.vs_qidian):
            print("文件不存在：%s" % a.vs_qidian)
            return
        if not a.qidian_book:
            print("还要给 --qidian-book <起点书号>（m.qidian.com/book/<这串数字>/）")
            return
        # 书号可以直接粘整条链接，比如 https://m.qidian.com/book/1045345742/
        bid = re.search(r'(\d{6,})', a.qidian_book)
        if not bid:
            print("书号没认出来：%s（应该是 book/ 后面那串数字）" % a.qidian_book)
            return
        return vs_qidian(a.vs_qidian, bid.group(1), log=print)

    if a.find:
        print("正在 %d 个候选站里找《%s》……" % (len(CANDIDATES) + len(a.extra_source), a.find))
        res = find_sources(a.find, extra=a.extra_source, log=print)
        if not res:
            print("候选站里都没找到这本书。")
            print("可以自己再找一个能打开的盗版站，把目录页 URL 直接丢给脚本，"
                  "它会按通用规则试抓。")
            return
        print("找到 %d 个可用书源（章节多的排前面）：" % len(res))
        for i, (base, title, url, n) in enumerate(res, 1):
            print("%2d. %-28s %-30s %5d 章" % (i, base, title[:28], n))
            print("    %s" % url)
        print("\n选章节数最多的那个，直接跑：")
        print('python 小说搜索器.py "%s" --out "%s.txt"' % (res[0][2], res[0][1]))
        return

    if a.search:
        site = site_by_key(a.site)
        if not site:
            print("没有这个站：%s" % a.site)
            return
        try:
            items = search(site, a.search)
        except Exception as e:
            print("搜索失败：%s" % e)
            return
        if not items:
            print("没搜到")
            return
        for i, (t, u, au) in enumerate(items, 1):
            print("%2d. %s  %s\n    %s" % (i, t, ("作者：" + au) if au else "", u))
        return

    if not a.url:
        ap.print_help()
        return

    # 直接丢一条起点书的链接进来：自动认书名 -> 找源 -> 抓 -> 对照起点
    mq = re.search(r'qidian\.com/book/(\d{5,})', a.url)
    if mq:
        return from_qidian(mq.group(1), out=a.out, skip_latest=a.skip_latest,
                           delay=a.delay, jobs=a.jobs, clean=not a.no_clean)

    if not pick_site(a.url):
        print("暂不支持这个站：%s" % a.url)
        print("已支持：" + "、".join(s["name"] for s in SITES))
        return

    if pick_site(a.url)["key"] == "generic":
        print("提示：这是个没见过的站，脚本按通用规则试抓（章节链接 = 目录路径/数字）。")
        print("     如果抓不到或内容不对，用 --find 书名 换个站。")

    if a.parts > 1:
        # 分段：把全书按章节数均分成 N 段，每段一个 TXT
        _, _, name, _, chapters = list_chapters(a.url, log=print, delay=a.delay)
        n = len(chapters) - a.skip_latest
        size = max(1, -(-n // a.parts))
        base = os.path.splitext(a.out)[0] if a.out else \
            os.path.join(os.getcwd(), safe_name(name))
        for k in range(a.parts):
            s = k * size + 1
            if s > n:
                break
            e = min(n, (k + 1) * size)
            out = "%s_%d.txt" % (base, k + 1)
            print("\n===== 第 %d/%d 段：第 %d~%d 章 -> %s ====="
                  % (k + 1, a.parts, s, e, os.path.basename(out)))
            grab(a.url, out=out, skip_latest=a.skip_latest, start=s,
                 limit=e - s + 1, delay=a.delay, jobs=a.jobs,
                 clean=not a.no_clean, fallback_url=a.fallback or None)
        return

    grab(a.url, out=a.out or None, skip_latest=a.skip_latest,
         limit=a.limit, start=a.start, delay=a.delay, jobs=a.jobs,
         clean=not a.no_clean, fallback_url=a.fallback or None)


if __name__ == "__main__":
    main()
