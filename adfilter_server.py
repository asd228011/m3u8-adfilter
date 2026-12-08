#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
m3u8-adfilter —— HLS 播放列表去广告代理

原理：影视聚合站会在正片中间插入独立的广告片段（广告本身是另一个视频文件，
被拼接进 m3u8 播放列表）。本工具在播放列表层面识别并剔除这些片段，
再把干净、地址完整的播放列表返回给播放器。

用法：
    python adfilter_server.py            # 默认监听 0.0.0.0:18089
    PORT=18089 python adfilter_server.py

然后把播放地址换成：
    http://本机IP:18089/api/hls?u=<原m3u8地址的urlencode>

浏览器脚本：
    访问 http://本机IP:18089/adfilter.user.js 安装（需要 Tampermonkey）

纯 Python 标准库，无第三方依赖。

仅供个人学习研究使用，详见 DISCLAIMER.md
"""
import json
import os
import re
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "18089"))
UA = os.environ.get("UA", "Mozilla/5.0 (Linux; Android 9) AppleWebKit/537.36 "
                         "Chrome/120 Safari/537.36")
TIMEOUT = int(os.environ.get("TIMEOUT", "10"))
DEBUG = os.environ.get("DEBUG", "0") == "1"

_logs = []


def log(msg):
    line = time.strftime("%H:%M:%S") + "  " + str(msg)
    _logs.append(line)
    del _logs[:-200]
    print(msg, flush=True)


# ---------------- 基础网络 ----------------
def _get(url, timeout=TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _resolve(base, ref):
    """把相对/根路径地址补全成完整 URL"""
    ref = ref.strip()
    if ref.lower().startswith(("http://", "https://")):
        return ref
    return urllib.parse.urljoin(base, ref)


# ---------------- 广告识别 ----------------
def _path_prefix(u, n=2):
    """取 URL 路径前 n 段。
    裸文件名（同目录）返回空串，避免每个文件被当成不同前缀。"""
    try:
        p = urllib.parse.urlsplit(u).path.strip("/")
        if "/" not in p:
            return ""
        return "/".join(p.split("/")[:n])
    except Exception:
        return ""


def strip_ads(text):
    """剔除插播广告，返回 (新文本, 剔除段数, 剔除秒数)

    三条规则：
      1) 源站标记     '# ppvod-ad-injected' 之后到下一个断点
      2) 路径前缀     分片目录与正片不同（广告是另一部片子）
      3) 断点短块     两个 #EXT-X-DISCONTINUITY 之间 ≤20 段且 ≤60 秒
    """
    entries = []
    cur = None
    for raw in text.splitlines():
        s = raw.strip()
        if s.startswith("#EXTINF:"):
            cur = raw
            continue
        if s and not s.startswith("#"):
            entries.append(["seg", cur, s])
            cur = None
            continue
        entries.append(["tag", raw, None])
        cur = None

    segs = [e for e in entries if e[0] == "seg"]
    if not segs:
        return text, 0, 0

    # ---- 规则 1：显式标记 ----
    marked = []
    in_ad = False
    cnt = 0
    for k, a, b in entries:
        if k == "tag":
            low = (a or "").lower()
            if "ad-injected" in low or "ad_injected" in low:
                in_ad = True
                cnt = 0
            elif in_ad and (a or "").strip().upper().startswith("#EXT-X-DISCONTINUITY") and cnt:
                in_ad = False
            continue
        marked.append(in_ad)
        if in_ad:
            cnt += 1

    # ---- 规则 2：路径前缀 ----
    from collections import Counter
    pref = Counter(_path_prefix(e[2]) for e in segs)
    dom, domn = pref.most_common(1)[0]
    by_prefix = [False] * len(segs)
    if domn >= sum(pref.values()) * 0.6:
        flags = [_path_prefix(e[2]) != dom for e in segs]
        i = 0
        while i < len(flags):
            if not flags[i]:
                i += 1
                continue
            j = i
            while j < len(flags) and flags[j]:
                j += 1
            if (j - i) <= 12:               # 只剔除短块（≤48 秒）
                for t in range(i, j):
                    by_prefix[t] = True
            i = j

    drop = [marked[i] or by_prefix[i] for i in range(len(segs))]

    # ---- 规则 3：断点之间的短块 ----
    bounds, seen = [], 0
    for k, a, b in entries:
        if k == "tag":
            if (a or "").strip().upper().startswith("#EXT-X-DISCONTINUITY"):
                bounds.append(seen)
        else:
            seen += 1
    for t in range(len(bounds) - 1):
        s, e = bounds[t], bounds[t + 1]
        if e <= s or (e - s) > 20:
            continue
        dur = 0.0
        for k, a, b in segs[s:e]:
            try:
                dur += float((a or "").split(":")[1].split(",")[0])
            except Exception:
                pass
        if dur <= 60.0 and len(segs) > (e - s) * 3:
            for i in range(s, e):
                drop[i] = True

    removed = sum(1 for d in drop if d)
    if not removed:
        return text, 0, 0

    out, si, secs = [], 0, 0.0
    for k, a, b in entries:
        if k != "seg":
            out.append(a if a is not None else "")
            continue
        if drop[si]:
            try:
                secs += float((a or "").split(":")[1].split(",")[0])
            except Exception:
                pass
            si += 1
            continue
        si += 1
        if a:
            out.append(a)
        out.append(b)
    return "\n".join(out) + "\n", removed, secs


# ---------------- 播放列表改写 ----------------
def rewrite_playlist(text, base_url):
    """把相对/根路径分片、密钥、初始化段全部改成完整 URL。
    部分播放器（如 Kodi 16 的 ffmpeg）无法正确处理 '/path/seg.ts' 这种写法。"""
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            out.append(raw)
            continue
        if line.startswith("#"):
            if 'URI="' in line:
                line = re.sub(r'URI="([^"]+)"',
                              lambda m: 'URI="' + _resolve(base_url, m.group(1)) + '"',
                              line)
            out.append(line)
            continue
        out.append(_resolve(base_url, line))
    return "\n".join(out) + "\n"


# ---------------- HTTP 服务 ----------------
USERSCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "adfilter.user.js")

PAGE = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>m3u8-adfilter</title>
<style>body{background:#0e1116;color:#cdd6e2;font:15px/1.7 system-ui,sans-serif;
max-width:760px;margin:40px auto;padding:0 20px}
h1{font-size:22px;color:#fff}a{color:#2ecc71}code{background:#1a2028;padding:2px 6px;border-radius:4px}
pre{background:#1a2028;padding:12px;border-radius:8px;overflow:auto}</style></head><body>
<h1>m3u8-adfilter</h1>
<p>HLS 播放列表去广告代理已运行。</p>
<h3>用法一：播放器直接使用</h3>
<pre>http://本机IP:PORT/api/hls?u=&lt;原地址urlencode&gt;</pre>
<h3>用法二：浏览器脚本</h3>
<p>安装 <a href="/adfilter.user.js">adfilter.user.js</a>（需要 Tampermonkey），
脚本会自动把页面里的 .m3u8 请求转到本代理。</p>
<h3>调试</h3>
<p><a href="/api/log">/api/log</a> 查看最近的处理记录。</p>
<p style="color:#8b95a5;font-size:13px;margin-top:30px">
仅供个人学习研究使用，不提供任何影视内容。</p>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "m3u8-adfilter/1.0"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", cache="no-store"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path, qs = parsed.path, urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/":
                self._send(200, PAGE, "text/html; charset=utf-8"); return

            if path == "/api/log":
                n = int((qs.get("n") or ["50"])[0])
                self._json({"ok": True, "logs": _logs[-n:]}); return

            if path == "/adfilter.user.js":
                host = self.headers.get("Host") or ("127.0.0.1:%d" % PORT)
                try:
                    with open(USERSCRIPT, "r", encoding="utf-8") as f:
                        js = f.read()
                except Exception:
                    self._send(404, "adfilter.user.js not found", "text/plain"); return
                js = js.replace("__PROXY__", "http://" + host + "/api/hls?u=")
                self._send(200, js, "application/javascript; charset=utf-8"); return

            if path == "/api/hls":
                src = (qs.get("u") or [""])[0]
                if not src.startswith("http"):
                    self._send(400, "bad url", "text/plain; charset=utf-8"); return
                try:
                    text = _get(src).decode("utf-8", "replace")
                except Exception as e:
                    self._send(502, "fetch failed: %s" % e, "text/plain; charset=utf-8"); return
                if "#EXTM3U" not in text:
                    self._send(502, "not a playlist", "text/plain; charset=utf-8"); return

                # master 播放列表：挑第一个变体
                if "#EXT-X-STREAM-INF" in text:
                    for line in text.splitlines():
                        line = line.strip()
                        if line and not line.startswith("#"):
                            try:
                                v = _resolve(src, line)
                                text = _get(v).decode("utf-8", "replace")
                                src = v
                            except Exception:
                                pass
                            break

                text, rm, secs = strip_ads(text)
                if rm:
                    log("已过滤广告 %d 段 / %.1f 秒  <- %s" % (rm, secs, src[:80]))
                out = rewrite_playlist(text, src)
                self._send(200, out, "application/vnd.apple.mpegurl; charset=utf-8"); return

            self._send(404, "not found", "text/plain; charset=utf-8")
        except Exception as e:
            log("error: %s" % e)
            try:
                self._send(500, "error", "text/plain; charset=utf-8")
            except Exception:
                pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False), cache="no-store")


if __name__ == "__main__":
    log("m3u8-adfilter 启动，端口 %d" % PORT)
    log("浏览器脚本: http://<本机IP>:%d/adfilter.user.js" % PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
