# -*- coding: utf-8 -*-
"""
抖音直播流解析器 · 腾讯云函数（SCF）版
=====================================

用途：把本机 Python 解析器搬到腾讯云函数上，得到一个国内能稳定访问的固定 HTTPS 地址，
      手机 / 别人的手机上打开「抖音直播监控室」也能真播，不需要开电脑。

部署方式（控制台粘贴即可，无需装依赖）：
  1. 腾讯云 → 云函数 SCF → 新建 → 从头开始
  2. 函数名称：douyin-live-api
  3. 运行环境：Python 3.9（或 3.10）
  4. 函数代码：把本文件全部内容粘贴进去，入口函数保持 index.main_handler
  5. 高级设置 → 内存 128MB、超时时间 20 秒
  6. 创建 → 函数管理 → 函数 URL（或「触发器 → 函数 URL」）→ 启用，得到
     https://xxxx-xxxx.ap-shanghai.tencentcloudapi.com/  这样的固定地址
  7. 浏览器打开 <函数URL>/ping ，看到 {"ok":true,...} 就成功了
  8. 把这个地址填进监控室页面「?」里��「公网解析器」，保存即可

接口（与电脑版解析器完全一致）：
  GET /ping                        → {"ok":true,"service":"douyin-live-helper",...}
  GET /room?rid=123456789&fresh=1  → 直播间信息 + hls/flv 流地址
  GET /batch?rids=1,2,3            → 批量
  GET /resolve?url=<分享链接>      → 展开短链拿房间号
"""

import json
import re
import time
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")

BASE = "https://live.douyin.com"
ENTER = BASE + "/webcast/room/web/enter/"
ENTER_QS = ("?aid=6383&app_name=douyin_web&live_id=1&device_platform=web"
            "&language=zh-CN&enter_from=web_live&cookie_enabled=true"
            "&screen_width=1920&screen_height=1080&browser_language=zh-CN"
            "&browser_platform=Win32&browser_name=Chrome&browser_version=122.0.0.0"
            "&is_need_double_stream=false&version_code=180800&web_rid=")

CACHE_TTL = 180                      # 房间信息缓存秒数（云函数实例内复用）
_cache = {}                          # rid -> (ts, payload)
_ttwid = {"value": "", "ts": 0}


def http_get(url, cookie=None, referer=BASE + "/", timeout=12):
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
    """抖音 web 接口需要 ttwid cookie，首次访问首页即可拿到。"""
    if _ttwid["value"] and time.time() - _ttwid["ts"] < 3600:
        return _ttwid["value"]
    try:
        _, headers = http_get(BASE + "/")
        for item in (headers.get_all("Set-Cookie") or []):
            m = re.search(r"ttwid=([^;]+)", item)
            if m:
                _ttwid["value"] = "ttwid=" + m.group(1)
                _ttwid["ts"] = time.time()
                return _ttwid["value"]
    except Exception:
        pass
    return _ttwid["value"]


def pick_url(d):
    """从 {清晰度: url} 里挑一个可用地址，优先 蓝光 > 超清 > 高清 > 第一个。"""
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
    except Exception:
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
        u = m.group(0).replace("\\u0026", "&")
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

    hit = _cache.get(rid)
    if use_cache and hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]

    payload = None
    cookie = ensure_ttwid()
    try:
        body, _ = http_get(ENTER + ENTER_QS + rid, cookie=cookie)
        payload = parse_api(json.loads(body.decode("utf-8", "ignore")))
        if payload:
            payload["rid"] = rid
    except Exception:
        pass

    if not payload or not payload.get("hls"):
        try:
            html, _ = http_get(BASE + "/" + rid, cookie=cookie, timeout=12)
            p2 = parse_html(html.decode("utf-8", "ignore"))
            if p2.get("hls"):
                p2["rid"] = rid
                if payload:
                    payload.update({"hls": p2["hls"], "flv": p2["flv"] or payload.get("flv", ""), "live": True})
                else:
                    payload = p2
        except Exception:
            pass

    if not payload:
        payload = {"ok": False, "rid": rid, "error": "拿不到这个直播间的流地址（可能没在直播）"}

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
            r = opener.open(req, timeout=10)
            r.read(65536)
            cur = r.geturl() or cur
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                cur = urllib.parse.urljoin(cur, e.headers["Location"])
                continue
            return {"ok": False, "url": cur, "error": "HTTP %s" % e.code}
        except Exception as e:
            return {"ok": False, "url": cur, "error": str(e)}
        m = re.search(r"(?:reflow/|share/live/)(\d{5,})", cur)
        if m:
            return {"ok": True, "rid": m.group(1), "url": cur}
        break
    m = re.search(r"live\.douyin\.com/(\d{5,})", cur) or re.search(r"(?:reflow/|share/live/)(\d{5,})", cur)
    if m:
        return {"ok": True, "rid": m.group(1), "url": cur}
    return {"ok": False, "url": cur, "error": "没能从短链里解析出房间号"}


CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    "Cache-Control": "no-store",
    "Content-Type": "application/json; charset=utf-8",
    "Content-Disposition": "inline",
}


def _resp(obj, code=200):
    return {
        "statusCode": code,
        "headers": CORS,
        "body": json.dumps(obj, ensure_ascii=False),
        "isBase64Encoded": False,
    }


def _query(event):
    """兼容「函数 URL」和「API 网关」两种事件格式。"""
    q = {}
    raw = event.get("queryString") or event.get("queryStringParameters") or {}
    if isinstance(raw, dict):
        q.update({k: v for k, v in raw.items() if v is not None})
    elif isinstance(raw, str):
        q.update({k: v[0] for k, v in urllib.parse.parse_qs(raw).items()})
    return q


def _path(event):
    p = event.get("path") or event.get("requestContext", {}).get("path") or "/"
    p = p.split("?")[0]
    for prefix in ("/release", "/default"):
        if p.startswith(prefix):
            p = p[len(prefix):] or "/"
    return p.rstrip("/") or "/"


def main_handler(event, context):
    # 预检
    method = (event.get("httpMethod") or event.get("requestContext", {}).get("http", {}).get("method") or "GET").upper()
    if method == "OPTIONS":
        return {"statusCode": 204, "headers": CORS, "body": ""}

    try:
        path = _path(event)
        q = _query(event)

        if path in ("/", "/ping"):
            return _resp({
                "ok": True,
                "service": "douyin-live-helper",
                "runtime": "tencent-scf",
                "hint": "GET /room?rid=房间号 · /batch?rids=1,2 · /resolve?url=分享链接",
            })

        if path == "/resolve":
            target = q.get("url") or ""
            if not target:
                return _resp({"ok": False, "error": "缺少 url 参数"}, 400)
            return _resp(resolve_url(urllib.parse.unquote(target)))

        if path == "/room":
            rid = q.get("rid") or ""
            return _resp(fetch_room(rid, use_cache=(q.get("fresh") or "0") != "1"))

        if path == "/batch":
            rids = [x for x in (q.get("rids") or "").split(",") if x.strip()]
            out = {}
            for r in rids[:30]:
                out[r] = fetch_room(r)
            return _resp({"ok": True, "rooms": out})

        return _resp({"ok": False, "error": "not found"}, 404)
    except Exception as e:
        return _resp({"ok": False, "error": str(e)}, 500)


# 兼容云函数默认入口命名
handler = main_handler


# ============ Vercel（@vercel/python）入口：class handler ============
try:
    from http.server import BaseHTTPRequestHandler as _VercelBase
except Exception:                                    # pragma: no cover
    _VercelBase = object


class vercel_handler(_VercelBase):
    """把 Vercel 的请求翻译成 SCF 事件格式，复用 main_handler。"""

    protocol_version = "HTTP/1.1"

    def _serve(self):
        from urllib.parse import urlsplit
        raw = self.path or "/"
        qs = raw.split("?", 1)[1] if "?" in raw else ""
        inner = qs[3:] if qs.startswith("ep=") else None
        if inner is not None:                        # 形如 /api/index?ep=/room?rid=123
            p, _, q = inner.partition("?")
            path, query = p, q
        else:
            u = urlsplit(raw)
            path, query = u.path, u.query
            if path.startswith("/api/index"):
                path = path[len("/api/index"):] or "/"
        ev = {"path": path, "queryString": query, "httpMethod": self.command}
        r = main_handler(ev, None)
        body = (r.get("body") or "").encode("utf-8")
        self.send_response(int(r.get("statusCode") or 200))
        for k, v in (r.get("headers") or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        self._serve()

    def do_HEAD(self):
        self._serve()

    def do_OPTIONS(self):
        self.send_response(204)
        for k, v in CORS.items():
            self.send_header(k, v)
        self.end_headers()

    def log_message(self, *a):
        pass
