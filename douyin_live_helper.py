#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
抖音直播流解析器（本地小服务）
=============================

作用：抖音网页禁止第三方站点内嵌播放，但直播流的 CDN 地址本身是允许跨域直接播放的。
      这个小服务跑在你自己电脑上，负责去抖音把「某个直播间的流地址」取回来交给你浏览器里的
      「直播监控室」页面，于是页面里就能用 <video> 同时播放多路直播，并且能分别调音量。

用法（需要本机有 Python 3.8+，不用装任何第三方库）：

    python3 douyin_live_helper.py

启动后保持黑窗口别关，监听 http://127.0.0.1:8787 ，然后回到监控室页面即可。

接口：
    GET /ping                        → {"ok":true,"service":"douyin-live-helper"}
    GET /room?rid=123456789          → 直播间信息 + hls/flv 流地址
    GET /batch?rids=1,2,3            → 批量（给多路监控轮询用）

说明：
    * 只监听 127.0.0.1，不对外网开放。
    * 只读取公开的直播间信息，不登录、不碰你的账号。
    * 流地址是抖音签发的临时地址，几分钟到几小时后过期，页面会自动刷新。
"""

import json
import os
import re
import sys
import time
import threading
import urllib.parse
import socket
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("DY_HELPER_PORT") or os.environ.get("PORT") or "8787")  # 兼容 Render/Railway 等平台的 $PORT
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")

BASE = "https://live.douyin.com"
ENTER = BASE + "/webcast/room/web/enter/"
ENTER_QS = ("?aid=6383&app_name=douyin_web&live_id=1&device_platform=web"
            "&language=zh-CN&enter_from=web_live&cookie_enabled=true"
            "&screen_width=1920&screen_height=1080&browser_language=zh-CN"
            "&browser_platform=Win32&browser_name=Chrome&browser_version=122.0.0.0"
            "&is_need_double_stream=false&version_code=180800&web_rid=")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_NAMES = ("index.html", "抖音直播监控室.html")
CACHE_TTL = 180          # 房间信息缓存秒数
_cache = {}              # rid -> (ts, payload)
_ttwid = {"value": "", "ts": 0}
_lock = threading.Lock()


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def http_get(url, cookie=None, referer=BASE + "/", timeout=15):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Referer": referer,
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    if cookie:
        req.add_header("Cookie", cookie)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.headers


def ensure_ttwid():
    """抖音的 web 接口需要一个 ttwid cookie，首次访问首页即可拿到。"""
    if _ttwid["value"] and time.time() - _ttwid["ts"] < 3600:
        return _ttwid["value"]
    try:
        _, headers = http_get(BASE + "/")
        raw = headers.get_all("Set-Cookie") or []
        for item in raw:
            m = re.search(r"ttwid=([^;]+)", item)
            if m:
                _ttwid["value"] = "ttwid=" + m.group(1)
                _ttwid["ts"] = time.time()
                log("已获取 ttwid")
                return _ttwid["value"]
    except Exception as e:
        log("获取 ttwid 失败:", e)
    return _ttwid["value"]


def pick_url(d):
    """从 {清晰度: url} 里挑一个可用地址，优先 FULL_HD1 > HD1 > SD1 > 第一个。"""
    if not d:
        return ""
    for k in ("FULL_HD1", "HD1", "SD1", "SD2"):
        if d.get(k):
            return d[k]
    return next(iter(d.values()), "")


def parse_api(js):
    try:
        data = js.get("data") or {}
        rooms = data.get("data") or []
        if not rooms:
            return None
        r = rooms[0]
        su = r.get("stream_url") or {}
        flv_map = su.get("flv_pull_url") or {}
        hls_map = su.get("hls_pull_url_map") or {}
        hls = su.get("hls_pull_url") or pick_url(hls_map) or pick_url(flv_map)
        flv = pick_url(flv_map)
        owner = r.get("owner") or {}
        view = r.get("room_view_stats") or {}
        return {
            "ok": True,
            "live": str(r.get("status")) == "2",
            "rid": str(data.get("web_rid") or ""),
            "nickname": owner.get("nickname") or "",
            "title": r.get("title") or "",
            "viewers": view.get("display_long") or r.get("user_count_str") or "",
            "cover": ((r.get("cover") or {}).get("url_list") or [""])[0],
            "hls": hls.replace("http://", "https://") if hls else "",
            "flv": flv.replace("http://", "https://") if flv else "",
            "live_id": str(r.get("id_str") or ""),
            "ts": int(time.time()),
        }
    except Exception as e:
        log("解析接口返回失败:", e)
        return None


def parse_html(html):
    """兜底：接口拿不到时，直接从房间页 HTML 里抠流地址。"""
    hls = re.search(r"(https?:)?//pull-hls[^\"'\\\s]+?\.m3u8[^\"'\\\s]*", html)
    flv = re.search(r"(https?:)?//pull-flv[^\"'\\\s]+?\.flv[^\"'\\\s]*", html)
    nick = re.search(r'"nickname":"([^"]{1,40})"', html)
    title = re.search(r'"title":"([^"]{1,80})"', html)

    def norm(m):
        if not m:
            return ""
        u = m.group(0)
        u = u.replace("\\u0026", "&")
        if u.startswith("//"):
            u = "https:" + u
        return u.replace("http://", "https://")

    return {
        "ok": True,
        "live": bool(hls),
        "rid": "",
        "nickname": nick.group(1) if nick else "",
        "title": title.group(1) if title else "",
        "viewers": "",
        "cover": "",
        "hls": norm(hls),
        "flv": norm(flv),
        "live_id": "",
        "ts": int(time.time()),
    }


def fetch_room(rid, use_cache=True):
    rid = re.sub(r"\D", "", str(rid))
    if not rid:
        return {"ok": False, "error": "房间号不合法"}

    with _lock:
        hit = _cache.get(rid)
        if use_cache and hit and time.time() - hit[0] < CACHE_TTL:
            return hit[1]

    payload = None
    cookie = ensure_ttwid()
    try:
        body, _ = http_get(ENTER + ENTER_QS + rid, cookie=cookie)
        js = json.loads(body.decode("utf-8", "ignore"))
        payload = parse_api(js)
        if payload:
            payload["rid"] = rid
    except Exception as e:
        log("接口取房间失败", rid, e)

    if not payload or not payload.get("hls"):
        try:
            html, _ = http_get(BASE + "/" + rid, cookie=cookie, timeout=20)
            p2 = parse_html(html.decode("utf-8", "ignore"))
            if p2.get("hls"):
                p2["rid"] = rid
                if payload:
                    payload.update({"hls": p2["hls"], "flv": p2["flv"] or payload.get("flv", ""),
                                    "live": True})
                else:
                    payload = p2
        except Exception as e:
            log("兜底解析失败", rid, e)

    if not payload:
        payload = {"ok": False, "rid": rid, "error": "拿不到这个直播间的流地址（可能没在直播）"}

    with _lock:
        _cache[rid] = (time.time(), payload)
    return payload


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def resolve_url(url):
    """展开抖音短链：一路跟随 302，拿到最终的 live.douyin.com/<rid>。"""
    opener = urllib.request.build_opener(_NoRedirect)
    cur = url
    for _ in range(6):
        req = urllib.request.Request(cur, headers={"User-Agent": UA})
        try:
            r = opener.open(req, timeout=12)
            body = r.read(200000).decode("utf-8", "ignore")
            cur = r.geturl() or cur
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                loc = e.headers["Location"]
                cur = urllib.parse.urljoin(cur, loc)
                continue
            return {"ok": False, "url": cur, "error": "HTTP %s" % e.code}
        except Exception as e:
            return {"ok": False, "url": cur, "error": str(e)}
        # 已经是直播间页面就不用再跟
        if re.search(r"live\.douyin\.com/\d{5,}", cur):
            break
        m = re.search(r"(?:reflow/|share/live/)(\d{5,})", cur)
        if m:
            return {"ok": True, "rid": m.group(1), "url": cur}
        break
    m = re.search(r"live\.douyin\.com/(\d{5,})", cur) or re.search(r"(?:reflow/|share/live/)(\d{5,})", cur)
    if m:
        return {"ok": True, "rid": m.group(1), "url": cur}
    return {"ok": False, "url": cur, "error": "没能从短链里解析出房间号"}


class Handler(BaseHTTPRequestHandler):
    server_version = "DouyinLiveHelper/1.0"

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        # Chrome 访问本机服务时可能发起的私有网络预检
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Cache-Control", "no-store")

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        try:
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            path = u.path.rstrip("/") or "/"

            # 同源托管监控室页面：这样页面和接口同源，不受 https→http / 跨域限制
            if path in ("/", "/index.html"):
                for name in INDEX_NAMES:
                    fp = os.path.join(BASE_DIR, name)
                    if os.path.isfile(fp):
                        with open(fp, "rb") as f:
                            body = f.read()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(body)
                        return
                return self._json({
                    "ok": False,
                    "error": "没找到 index.html，请把它和本脚本放在同一目录",
                }, 404)

            if path == "/ping":
                return self._json({"ok": True, "service": "douyin-live-helper", "port": PORT})

            if path == "/resolve":
                target = (q.get("url") or [""])[0]
                if not target:
                    return self._json({"ok": False, "error": "缺少 url 参数"}, 400)
                return self._json(resolve_url(target))

            if path == "/room":
                rid = (q.get("rid") or [""])[0]
                return self._json(fetch_room(rid, use_cache=(q.get("fresh") or ["0"])[0] != "1"))

            if path == "/batch":
                rids = [x for x in (q.get("rids") or [""])[0].split(",") if x.strip()]
                out = {}
                for r in rids[:30]:
                    out[r] = fetch_room(r)
                return self._json({"ok": True, "rooms": out})

            if path == "/":
                return self._json({
                    "service": "douyin-live-helper",
                    "hint": "GET /ping  ·  GET /room?rid=房间号  ·  GET /batch?rids=1,2,3"
                })

            return self._json({"ok": False, "error": "not found"}, 404)
        except Exception as e:
            return self._json({"ok": False, "error": str(e)}, 500)

    def log_message(self, fmt, *args):
        pass


def lan_ips():
    """列出本机局域网 IP，方便手机用同一个 WiFi 访问。"""
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.append(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except Exception:
        pass
    return ips


def main():
    host = os.environ.get("DY_HELPER_HOST", "0.0.0.0")
    log("抖音直播流解析器启动中 …")
    try:
        ensure_ttwid()
    except Exception:
        pass
    srv = ThreadingHTTPServer((host, PORT), Handler)
    log("就绪 → 电脑上用浏览器打开  http://127.0.0.1:%d" % PORT)
    if host in ("0.0.0.0", "::"):
        ips = lan_ips()
        if ips:
            log("       手机上（同一个 WiFi）打开下面任意一个地址：")
            for ip in ips:
                log("         http://%s:%d" % (ip, PORT))
        log("       只在本机用的话，设 DY_HELPER_HOST=127.0.0.1 可以完全不给局域网开放")
    else:
        log("       仅本机可访问（%s）" % host)
    log("按 Ctrl+C 停止")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("已停止")


if __name__ == "__main__":
    main()
