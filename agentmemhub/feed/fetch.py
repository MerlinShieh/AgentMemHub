# -*- coding: utf-8 -*-
"""取回与抽取：HTTP 抓取（浏览器 UA + 代理 + 超时）→ 正文抽取 → 图片本地化。

为什么这些必须在**脚本**里做，而不是把原件交给 LLM（§7.0.1）
==========================================================
2026-10-12 用真实样本实测：**公众号文章页面 3.6 MB，去掉标签后正文只有 4,320 字**
（信噪比 **0.1%**）。把原件喂模型 ≈ 90 万 token 换 4 KB 内容，而且模型还要自己在
噪声里找正文。脚本先抽成纯文本再交给下游，便宜两三个数量级、且**确定性**。

UA 是硬需求（实测）
==================
同一个公众号链接：不带浏览器 UA 只拿到 **18 KB 的桩页**，带 UA 才拿到 **3.6 MB 真页**。
所以默认 UA 必须是浏览器形态 —— 这不是"伪装"，是**拿到作者意图公开的那份文档**。

出网校验（SSRF）
================
`fetch()` 是投喂模块唯一的出网口。除了字面量私网/回环/云元数据与数字形主机名
（`127.1`、`0x7f000001` 这类 libc 历史写法）之外，**每个域名每一跳都解析并校验全部
IP**，再把连接钉到通过校验的地址上（`Host` + TLS SNI 仍用原域名）。因此不能用
`HTTP_PROXY` 让代理替我们访问内网：这里固定 `trust_env=False`，不读系统代理/netrc。
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote, urljoin, urlparse

from .base import FeedError

#: 浏览器形态 UA —— 见模块 docstring（无它拿不到公众号真页）
DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

#: 微信内置浏览器 UA（公众号的"正常访客"形态）
WECHAT_UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7 Build/TQ3A.230805.001) "
             "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 "
             "Chrome/116.0.0.0 Mobile Safari/537.36 "
             "MicroMessenger/8.0.40.2420(0x28002837) WeChat/arm64")

#: markdown / HTML 里的图片引用
_IMG_RE = re.compile(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)")
#: ⚠️ **不能限定 `https?://`**：相对路径的图片（`/static/a.png`、`assets/a.png`）极常见。
#: 早先那版只匹配绝对 URL ⇒ 相对路径的图**从来没被本地化过** ——
#: 公众号恰好全用绝对 URL 才没暴露，普通网站与本地另存的网页则一张都留不下
#: （2026-10-15 用本地 HTML 测试时发现）。改成匹配任意 src，由下游决定
#: "按 URL 取" 还是 "按文件系统读"。
_HTML_IMG_RE = re.compile(
    rb"<img[^>]+?(?:data-src|src)\s*=\s*[\"']([^\"']+)[\"']", re.I)
#: 不需要（也无法）取回的协议 —— `data:` 是内嵌 base64，本来就在文件里
_SKIP_SCHEMES = ("data:", "javascript:", "mailto:", "about:", "tel:")


@dataclass
class Fetched:
    """一次取回的结果。**原始字节必须留着** —— 它是落 `raw/` 的第 1 段物料。"""

    url: str                       # 最终 URL（跟随重定向之后）
    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")


#: 即使手动跟跳，也不许无限套娃
_MAX_REDIRECTS = 3

_PRIVATE_HOSTS = ("localhost", "localhost.localdomain", "ip6-localhost")

#: 云厂商元数据服务的固定域名。各家不同（且还有自建），但常见的都在这里；
#: 正常投喂不会碰到这些名字，宁可多列。
_METADATA_HOSTS = (
    "metadata.google.internal", "metadata.goog", "metadata.azure.com",
    "instance-data", "instance-data.ec2.internal",
)

#: 云内网段：阿里云/腾讯云的元数据地址常落在 100.64/10（运营商级 NAT 段），
#: 而 `IPv4Address("100.100.100.200").is_private` 是 **False** —— 只靠 is_private
#: 拦不住（2026-10-26 审计实测）。
_EXTRA_NETS = tuple(ipaddress.ip_network(n) for n in ("100.64.0.0/10",))


def _looks_numeric_host(h: str) -> bool:
    """`2130706433` / `0x7f.0.0.1` / `0177.0.0.1` 这类"数字形"主机名。

    它们都不是合法 IP 字面量（`ipaddress` 直接 ValueError），但 libc 的
    `getaddrinfo` / `inet_aton` 会按 IPv4 的历史写法解析成 127.0.0.1 ——
    放过去等于把整条私网判定绕开。正常域名不会是纯数字或 0x 点分段。
    """
    # IPv4 的历史写法允许 1–4 段（`127.1`）、十六进制整段（`0x7f000001`）
    # 与八进制前导 0（`0177.0.0.1`）—— 只认"恰好 4 段"仍然漏。
    parts = h.split(".")
    if not 1 <= len(parts) <= 4:
        return False
    for p in parts:
        if not p:
            return False
        if p[:2].lower() == "0x":
            if not p[2:] or any(c not in "0123456789abcdef" for c in p[2:].lower()):
                return False
        elif not p.isdigit():
            return False
    return True


def _is_private_host(host: str) -> bool:
    """主机名是否指向本机/内网/云元数据。

    只做**字面判定**（主机名 + IP 字面量）；域名解析后的校验与连接钉址在
    `_resolve_public_hosts()` / `fetch()` 里做，不在本函数里做（测试与调用方
    把它当纯函数用）。
    """
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return True
    if h in _PRIVATE_HOSTS or h.endswith(".localhost"):
        return True
    if h in _METADATA_HOSTS or h.startswith("metadata."):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        # 域名：普通域名交给连接层；"数字形"主机名是绕过手法，直接拒。
        return _looks_numeric_host(h)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if any(ip in net for net in _EXTRA_NETS if ip.version == net.version):
        return True
    return (ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_reserved or ip.is_multicast or ip.is_unspecified)


def _resolve_public_hosts(host: str, port: int) -> list[str]:
    """解析域名并校验**全部** A/AAAA；返回可连接的 IP 字符串列表。

    公网域名可能同时解析出公网与内网地址（或一个域名在两次查询间变脸）——
    只要有一条私有就整条拒绝；随后 `fetch()` 直接把连接钉到这里的解析结果，
    因此两次 DNS 之间没有重绑定时间窗。
    """
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if _is_private_host(host):
            raise FeedError("拒绝抓取本机/内网地址：%s" % host,
                            kind="fetch", retryable=False)
        return [str(ip)]
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise FeedError("域名解析失败：%s（%s）" % (host, e),
                        kind="fetch", retryable=False)
    addrs: list[str] = []
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        if addr in addrs:
            continue
        if _is_private_host(addr):
            raise FeedError("拒绝抓取本机/内网地址：%s → %s" % (host, addr),
                            kind="fetch", retryable=False)
        addrs.append(addr)
    if not addrs:
        raise FeedError("域名没有可用地址：%s" % host,
                        kind="fetch", retryable=False)
    return addrs


def _validate_public_url(url: str) -> tuple[str, str, int, list[str]]:
    """校验 scheme 与主机（含 DNS 解析结果），返回 `(host, ascii_host, port, addrs)`。"""
    p = urlparse(str(url or "").strip())
    scheme = (p.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise FeedError("只支持 http/https 链接，拒绝：%s" % (scheme or "(空 scheme)"),
                        kind="fetch", retryable=False)
    host = p.hostname or ""
    if _is_private_host(host):
        raise FeedError("拒绝抓取本机/内网地址：%s" % (host or "(无主机名)"),
                        kind="fetch", retryable=False)
    try:
        port = p.port or (443 if scheme == "https" else 80)
    except ValueError:
        raise FeedError("端口不合法：%s" % url, kind="fetch", retryable=False)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        ascii_host = str(ip)
    else:
        try:
            ascii_host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise FeedError("主机名不合法：%s" % host, kind="fetch", retryable=False)
    addrs = _resolve_public_hosts(ascii_host, port)
    return host, ascii_host, port, addrs


def _assert_public_url(url: str) -> None:
    """只放行 http/https，且主机字面量与**解析出的全部 IP** 都不是本机/内网。"""
    _validate_public_url(url)


def fetch(url: str, *, timeout: float = 20.0, ua: str = DEFAULT_UA,
          referer: str = "", extra_headers: Optional[dict] = None,
          max_bytes: int = 8 * 1024 * 1024) -> Fetched:
    """抓一个 URL。失败抛 `FeedError(kind="fetch")`（可重试）。

    `max_bytes` 是**防呆上限**：正常文章远小于它，而"抓到一个无限流"会拖死整批
    （实测那份公众号真页 3.6 MB，8 MB 上限留足余量）。
    """
    # **测试沙箱熔断**：这是本模块唯一的出网口，测试必须替身化
    from agentmemhub.logs import SANDBOX_ENV
    if os.environ.get(SANDBOX_ENV):
        raise FeedError("测试沙箱禁止出网（%s 已置）—— 请 mock `feed.fetch.fetch`"
                        % SANDBOX_ENV, kind="fetch", retryable=False)

    _assert_public_url(url)

    import httpx

    headers = {"User-Agent": ua,
               "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
               "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
    if referer:
        headers["Referer"] = referer
    headers.update(extra_headers or {})
    try:
        # **不自动跟随重定向**：每一跳都重新校验目标。自动跟随等于把
        # 「公网 URL →302→ 内网地址」这条绕过路径直接敞开（经典 SSRF）。
        # trust_env=False：不读 HTTP_PROXY —— 代理会替我们连目标，白名单
        # 校验过的 IP 就失效了（且代理侧 DNS 可能与我们解析的不同）。
        with httpx.Client(timeout=timeout, follow_redirects=False,
                          trust_env=False) as c:
            for _hop in range(_MAX_REDIRECTS + 1):
                host, ascii_host, port, addrs = _validate_public_url(url)
                u = httpx.URL(url)
                # Host 头要带非默认端口；IPv6 字面量要加方括号。
                host_header = ascii_host if ":" not in ascii_host else "[%s]" % ascii_host
                if port != (443 if u.scheme == "https" else 80):
                    host_header += ":%d" % port
                last_err: Exception | None = None
                answered = None
                for addr in addrs:
                    # 把连接钉在已校验的 IP 上；TLS 证书校验/SNI/Host 仍用原域名。
                    try:
                        with c.stream(
                            "GET", u.copy_with(host=addr),
                            headers={**headers, "Host": host_header},
                            extensions={"sni_hostname": ascii_host},
                        ) as r:
                            loc = r.headers.get("location")
                            status = int(r.status_code)
                            if status in (301, 302, 303, 307, 308) and loc:
                                answered = ("redirect", loc)
                                break
                            chunks: list[bytes] = []
                            got = 0
                            for chunk in r.iter_bytes():
                                chunks.append(chunk)
                                got += len(chunk)
                                if got > max_bytes:
                                    raise FeedError(
                                        "响应超过 %d MB 上限，已中止" % (max_bytes // 1048576),
                                        kind="fetch", retryable=False)
                            answered = ("ok", status, b"".join(chunks),
                                        {k.lower(): v for k, v in r.headers.items()})
                            break
                    except FeedError:
                        raise
                    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                        last_err = e
                    except httpx.TimeoutException:
                        # 已连上但读超时：不换 IP 重试（再等一轮也只是更慢），
                        # 交给外层统一包成可重试的 FeedError。
                        raise
                if answered is None:
                    raise last_err or RuntimeError("没有可用地址")
                if answered[0] == "redirect":
                    url = urljoin(url, answered[1])
                    continue
                _, status, body, resp_headers = answered
                return Fetched(url=url, status=status, body=body, headers=resp_headers)
            raise FeedError("重定向次数超过 %d 次，已中止" % _MAX_REDIRECTS,
                            kind="fetch", retryable=False)
    except FeedError:
        raise
    except Exception as e:                  # noqa: BLE001 —— 网络层任何异常都算取回失败
        raise FeedError("取回失败：%s: %s" % (type(e).__name__, str(e)[:200]),
                        kind="fetch", retryable=True)


def extract_article(html: bytes, url: str = "") -> tuple[str, dict[str, Any]]:
    """正文抽取（trafilatura，输出 **markdown**）。返回 `(markdown, metadata)`。

    为什么用 markdown 而不是纯文本：正文里的**标题层级、列表、表格、代码块**是知识结构，
    纯文本会把它们全抹平（而我们的交付物本身就是 markdown）。

    抽不出来时返回空串（由调用方按质量自评决定"降级/兜底"，不在这里抛）。
    """
    try:
        import trafilatura
    except ImportError as e:                # pragma: no cover —— 依赖缺失要说清楚
        raise FeedError("缺少 trafilatura（正文抽取依赖）：%s" % e,
                        kind="convert", retryable=False)
    md = trafilatura.extract(html, url=url or None, output_format="markdown",
                             include_links=True, include_images=True,
                             include_tables=True, include_comments=False,
                             favor_recall=True) or ""
    meta: dict[str, Any] = {}
    try:
        m = trafilatura.extract_metadata(html, default_url=url or None)
        if m is not None:
            for k in ("title", "author", "date", "sitename", "url", "description"):
                v = getattr(m, k, None)
                if v:
                    meta[k] = v
    except Exception:                       # noqa: BLE001 —— 元数据抽不到不影响正文
        pass
    return md.strip(), meta


def visible_text_len(html: bytes) -> int:
    """页面**可见文本**的字数（去 script/style/标签）。

    这是衡量抽取质量的正确分母 —— 实证：公众号真页 3.6 MB 里可见文本只有 4,320 字，
    若拿"抽出的正文 / 原始 HTML 字节"算，**抽得完美也只有 0.1%**，会把好结果判成低质
    （2026-10-12 真机验收踩到）。
    """
    s = html.decode("utf-8", "replace")
    s = re.sub(r"<script.*?</script>|<style.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<!--.*?-->", " ", s, flags=re.S)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"&nbsp;|&amp;|&quot;|&#39;|&lt;|&gt;", " ", s)
    return len(re.sub(r"\s+", " ", s).strip())


def doc_time_with_source(meta: dict, headers: dict, *, fallback: float
                         ) -> tuple[int, str]:
    """同 `doc_time_of`，但**连来源一起返回**（`metadata` / `headers` / `fallback`）。

    为什么要来源：调用方要据此决定"要不要告警缺发布时间"。公众号真页里
    **没有** `#publish_time` 元素（实测：它只出现在 URL 编码的 JSON 里），
    但 trafilatura 的 metadata **能给出正确日期** —— 那种情况不该告警。
    """
    import time
    d = str(meta.get("date") or "").strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return int(time.mktime(time.strptime(d[:len(fmt) + 2], fmt))), "metadata"
        except Exception:                   # noqa: BLE001 —— 换个格式再试
            continue
    lm = str((headers or {}).get("last-modified") or "")
    if lm:
        try:
            from email.utils import parsedate_to_datetime
            return int(parsedate_to_datetime(lm).timestamp()), "headers"
        except Exception:                   # noqa: BLE001
            pass
    return int(fallback), "fallback"


def doc_time_of(meta: dict, headers: dict, *, fallback: float) -> int:
    """文档自身时间：元数据日期 > HTTP `Last-Modified` > 兜底（抓取时刻）。

    严格按这个顺序的理由与 `distill._origin_time` 一致：召回的时间衰减按
    "知识产生时间"算，用抓取时刻会让旧文章显得"刚产生"。
    """
    return doc_time_with_source(meta, headers, fallback=fallback)[0]


def _local_image_path(src: str, base_dir) -> Optional[str]:
    """`src` 是"相对于本地 HTML 文件"的图片路径吗？是就返回它的实际路径。

    为什么要单独判：**本地另存的网页**（浏览器"另存为"、测试工具导出的报告）里，
    图片引用是**文件系统相对路径**（`xxx_files/1.png` 或 `../img/a.png`），
    拿 `urljoin` 去解析只会得到一堆打不开的 URL。
    """
    if not base_dir:
        return None
    s = (src or "").strip()
    if not s or s.startswith(("http://", "https://", "//", "data:", "mailto:",
                              "javascript:", "#")):
        return None
    try:
        p = Path(unquote(urlparse(s).path))
    except Exception:                        # noqa: BLE001
        return None
    base = Path(base_dir).resolve()
    # 必须落在**本地网页所在目录**之内。不加这道校验，投喂一个另存的 .html
    # （正文写 `<img src="C:/Users/<me>/.ssh/id_rsa">` 或 `../../.ssh/id_rsa`）
    # 就能把任意可读文件当图片读进来、落进 mirror 并可经面板取回。
    cand = (base / p if not p.is_absolute() else p).resolve()
    try:
        cand.relative_to(base)
    except ValueError:
        return None
    return str(cand) if cand.is_file() else None


def localize_html_images(html: bytes, *, page_url: str, put_bytes,
                         referer: str = "", timeout: float = 20.0,
                         base_dir=None
                         ) -> tuple[bytes, int, list[str]]:
    """**在 HTML 层面**把外链图片换成本地引用（下载进 `mirror/`），再交给抽取器。

    为什么改在抽取**之前**：trafilatura 的 markdown 序列化**实测会丢图片**
    （真实公众号页 14 张 `<img>` → markdown **0 张**）。改在 HTML 层之后：
      · 图片**必定落进 `mirror/`**（三段保留里的第 2 段，知识库要能长期读）；
      · 抽取器若输出图片，引用**已经是本地相对路径** —— 不再依赖图床、不再受防盗链影响。

    `base_dir` 非空表示"这是一份**本地另存**的 HTML"：此时相对路径的图
    按**文件系统**读（见 `_local_image_path`），不走网络 —— 那些网页往往
    早就打不开了，但图片还躺在同级目录里。

    返回 `(新 HTML, 本地化张数, 警告)`。单张失败只记警告（一张图挂了不该让整篇进不来）。
    """
    urls: list[str] = []
    for m in _HTML_IMG_RE.finditer(html):
        u = m.group(1).decode("utf-8", "replace")
        if u not in urls:
            urls.append(u)
    if not urls:
        return html, 0, []
    mapping: dict[str, str] = {}
    warns: list[str] = []
    for u in urls:
        if u.lower().startswith(_SKIP_SCHEMES) or u.startswith("#"):
            continue                         # 内嵌图/锚点：本来就取不到，也不算失败
        local = _local_image_path(u, base_dir)
        if local is not None:
            try:
                mapping[u] = put_bytes(u, Path(local).read_bytes())
            except Exception as e:           # noqa: BLE001 —— 单张失败不阻断整篇
                warns.append("本地图片读取失败：%s（%s）" % (u[:50], str(e)[:60]))
            continue
        try:
            f = fetch(urljoin(page_url, u), timeout=timeout,
                      referer=referer or page_url)
            if f.status == 200 and f.body:
                mapping[u] = put_bytes(u, f.body)
            else:
                warns.append("图片下载失败（HTTP %s）：%s" % (f.status, u[:70]))
        except Exception as e:              # noqa: BLE001 —— 单张失败不阻断整篇
            warns.append("图片下载失败：%s（%s）" % (u[:50], str(e)[:60]))
    # **只替换 `<img src>` 那一段**（2026-12-08 修）：此前对整篇 HTML 做
    # `bytes.replace(u, rel)`，而 `u` 是**没有长度下限**的相对 src —— 本地另存页
    # 里 `<img src="1">` / `src="a"` 很常见（导出工具按序号命名），一次替换会把
    # 正文里的所有数字 `1`、`<script>` 里的 JSON 全部改掉，抽出来的 markdown
    # 直接是垃圾，而质量自评也不会发现（它基于同一份被改坏的 HTML）。
    def _sub(m):
        raw = m.group(1).decode("utf-8", "replace")
        rel = mapping.get(raw)
        if rel is None:
            return m.group(0)
        # `html` 是 bytes，回调必须返回 bytes
        relb = rel.encode("utf-8")
        g0 = m.group(0)
        s, e = m.span(1)
        rs, re_ = s - m.start(), e - m.start()
        return g0[:rs] + relb + g0[re_:]

    out = _HTML_IMG_RE.sub(_sub, html)
    return out, len(mapping), warns


def looks_like_verify_page(html: bytes) -> str:
    """识别"这不是文章，是反爬/异常页"。返回原因（空串 = 正常）。

    实测知识：非浏览器 UA 时公众号返回 18 KB 桩页；某些文章直接给"环境异常/去验证"。
    **检测到就不硬闯** —— 交给兜底通路（另存 HTML / `--stdin` 粘贴），
    因为反爬是军备竞赛，硬闯只会让整条链路变得不可预测（计划 §7.6）。
    """
    s = html[:200000].decode("utf-8", "replace")
    for mark in ("环境异常", "去验证", "请在微信客户端打开", "参数错误",
                 "该内容已被发布者删除", "此内容因违规无法查看",
                 "此内容发送失败无法查看", "你的网络环境存在风险"):
        if mark in s:
            return mark
    # 桩页特征：有验证脚本且几乎没有正文
    if len(html) < 40000 and "<title></title>" in s and "js_content" not in s:
        return "疑似反爬桩页（体积小、无正文容器、标题为空）"
    return ""


def is_probably_js_rendered(html: bytes, extracted: str) -> bool:
    """SPA 判据（**客观**）：抽出的正文相对 HTML 太小、且命中 SPA 标记。

    命中后的处置**当前只有一种**：如实失败 + 给出人可走的兜底通路
    （另存为 HTML / `--stdin`）。计划 §7.2.1 的 Playwright 二级渲染**尚未实现** ——
    曾有过 `feed.fetch.renderer` 开关，但它没有任何读取点（假开关），
    2026-10-15 已删除；这个判据保留，因为"报错说清原因"本身就有用。
    """
    if len(html) < 20000:
        return False
    ratio = len(extracted) / max(1, len(html))
    if ratio >= 0.03:                       # 正文占比 ≥3% 就当静态页
        return False
    s = html[:400000].decode("utf-8", "replace")
    for mark in ("__NEXT_DATA__", 'id="app"', 'id="root"', "window.__NUXT__",
                 "data-reactroot"):
        if mark in s:
            return True
    return False


def same_site(a: str, b: str) -> bool:
    """同站判定（图片/链接重写时用）。"""
    try:
        return urlparse(a).netloc.split(":")[0] == urlparse(b).netloc.split(":")[0]
    except Exception:                       # noqa: BLE001
        return False
