/**
 * 抖音直播流解析器 · Cloudflare Worker 版
 * =====================================
 * 作用：把「抖音房间号 → 直播流地址」这一步放到公网服务器上做，
 *      于是 https://amarsming.github.io/douyin_live/ 这样的 https 页面
 *      （包括手机、朋友）也能直接播多路直播，不需要任何本机服务。
 *
 * 部署（5 分钟）：
 *   1. 打开 https://dash.cloudflare.com → 左侧 Workers & Pages → Create → Worker
 *   2. 起个名字（例如 douyin-live-api）→ Deploy
 *   3. 点 Edit code，把本文件全部内容粘进去，覆盖默认代码 → Deploy
 *   4. 记下你的地址，形如 https://douyin-live-api.你的子域.workers.dev
 *   5. 打开监控室页面 → 右上角「⚙ 解析器」→ 把地址粘进去 → 保存
 *
 * 接口（与 Python 版一致）：
 *   GET /ping                 → 健康检查
 *   GET /room?rid=123&fresh=1 → 房间信息 + hls/flv 流地址
 *   GET /batch?rids=1,2,3     → 批量
 *   GET /resolve?url=<编码>    → 短链 / 分享文案 → 房间号
 *
 * 说明：只读公开的直播间信息，不登录、不接触任何账号；流地址由抖音签发，过期后页面会自动刷新。
 */

const BASE = "https://live.douyin.com";
const ENTER = BASE + "/webcast/room/web/enter/";
const ENTER_QS =
  "?aid=6383&app_name=douyin_web&live_id=1&device_platform=web" +
  "&language=zh-CN&enter_from=web_live&cookie_enabled=true" +
  "&screen_width=1920&screen_height=1080&browser_language=zh-CN" +
  "&browser_platform=Win32&browser_name=Chrome&browser_version=122.0.0.0" +
  "&is_need_double_stream=false&version_code=180800&web_rid=";

const UA =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36";

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET,OPTIONS",
  "Access-Control-Allow-Headers": "*",
  "Access-Control-Allow-Private-Network": "true",
  "Access-Control-Max-Age": "86400",
};

/**
 * 只允许你自己的页面调用，防止被别人扫到拿去当免费代理。
 * 默认放行：github.io 上的页面、本机/局域网页面、命令行自测（无 Origin）。
 * 你自己换了托管域名就把它加进 ALLOW_ORIGINS，或者留空数组 = 谁都能调。
 */
const ALLOW_ORIGINS = [/^https?:\/\/[\w.-]*\.github\.io$/, /^https?:\/\/localhost(:\d+)?$/, /^https?:\/\/127\.0\.0\.1(:\d+)?$/, /^https?:\/\/\d{1,3}(\.\d{1,3}){3}(:\d+)?$/];

function originAllowed(req) {
  const o = req.headers.get("Origin") || req.headers.get("Referer") || "";
  if (!o) return true; // 命令行 / curl 自测
  if (!ALLOW_ORIGINS.length) return true;
  return ALLOW_ORIGINS.some((re) => re.test(o));
}

const CACHE_TTL = 180; // 秒
const roomCache = new Map(); // rid -> { ts, payload }
let ttwid = { value: "", ts: 0 };

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store", ...CORS },
  });
}

function headers(cookie) {
  const h = {
    "User-Agent": UA,
    Referer: BASE + "/",
    Accept: "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9",
  };
  if (cookie) h.Cookie = cookie;
  return h;
}

async function ensureTtwid() {
  if (ttwid.value && Date.now() / 1000 - ttwid.ts < 3600) return ttwid.value;
  try {
    const r = await fetch(BASE + "/", { headers: headers(), redirect: "follow" });
    // Workers: 多个 Set-Cookie 可能被合并成一条字符串
    const raw = r.headers.get("set-cookie") || "";
    const m = raw.match(/ttwid=([^;,\s]+)/);
    if (m) {
      ttwid = { value: "ttwid=" + m[1], ts: Date.now() / 1000 };
    }
  } catch (e) {
    /* 忽略，下面会走兜底 */
  }
  return ttwid.value;
}

function pickUrl(d) {
  if (!d) return "";
  for (const k of ["FULL_HD1", "HD1", "SD1", "SD2"]) if (d[k]) return d[k];
  const v = Object.values(d);
  return v.length ? v[0] : "";
}

function https(u) {
  return (u || "").replace(/^http:\/\//, "https://");
}

function parseApi(js) {
  try {
    const data = (js && js.data) || {};
    const rooms = data.data || [];
    if (!rooms.length) return null;
    const r = rooms[0];
    const su = r.stream_url || {};
    const flvMap = su.flv_pull_url || {};
    const hlsMap = su.hls_pull_url_map || {};
    const hls = su.hls_pull_url || pickUrl(hlsMap) || pickUrl(flvMap);
    const flv = pickUrl(flvMap);
    const owner = r.owner || {};
    const view = r.room_view_stats || {};
    return {
      ok: true,
      live: String(r.status) === "2",
      rid: String(data.web_rid || ""),
      nickname: owner.nickname || "",
      title: r.title || "",
      viewers: view.display_long || r.user_count_str || "",
      cover: ((r.cover || {}).url_list || [""])[0] || "",
      hls: https(hls),
      flv: https(flv),
      live_id: String(r.id_str || ""),
      ts: Math.floor(Date.now() / 1000),
    };
  } catch (e) {
    return null;
  }
}

function parseHtml(html) {
  const pick = (re) => {
    const m = html.match(re);
    if (!m) return "";
    let u = m[0].replace(/\\u0026/g, "&");
    if (u.startsWith("//")) u = "https:" + u;
    return https(u);
  };
  const hls = pick(/(https?:)?\/\/pull-hls[^"'\\\s]+?\.m3u8[^"'\\\s]*/);
  const flv = pick(/(https?:)?\/\/pull-flv[^"'\\\s]+?\.flv[^"'\\\s]*/);
  const nick = html.match(/"nickname":"([^"]{1,40})"/);
  const title = html.match(/"title":"([^"]{1,80})"/);
  return {
    ok: true,
    live: !!hls,
    rid: "",
    nickname: nick ? nick[1] : "",
    title: title ? title[1] : "",
    viewers: "",
    cover: "",
    hls,
    flv,
    live_id: "",
    ts: Math.floor(Date.now() / 1000),
  };
}

async function fetchRoom(rid, useCache) {
  rid = String(rid || "").replace(/\D/g, "");
  if (!rid) return { ok: false, error: "房间号不合法" };

  if (useCache) {
    const hit = roomCache.get(rid);
    if (hit && Date.now() / 1000 - hit.ts < CACHE_TTL) return hit.payload;
  }

  let payload = null;
  const cookie = await ensureTtwid();

  try {
    const r = await fetch(ENTER + ENTER_QS + rid, { headers: headers(cookie) });
    const txt = await r.text();
    if (txt) payload = parseApi(JSON.parse(txt));
    if (payload) payload.rid = rid;
  } catch (e) {
    /* 走兜底 */
  }

  if (!payload || !payload.hls) {
    try {
      const r2 = await fetch(BASE + "/" + rid, { headers: headers(cookie) });
      const p2 = parseHtml(await r2.text());
      if (p2.hls) {
        p2.rid = rid;
        payload = payload
          ? { ...payload, hls: p2.hls, flv: p2.flv || payload.flv || "", live: true }
          : p2;
      }
    } catch (e) {
      /* 忽略 */
    }
  }

  if (!payload) return { ok: false, error: "取不到直播间信息，可能房间号不对或抖音限制" };
  payload.rid = rid;
  roomCache.set(rid, { ts: Date.now() / 1000, payload });
  return payload;
}

/** 短链 / 分享文案 → 房间号 */
async function resolve(url) {
  const m0 = String(url || "").match(/(?:live\.douyin\.com|webcast\.amemv\.com\/webcast\/reflow)\/(\d{5,})/);
  if (m0) return { ok: true, rid: m0[1], url: "https://live.douyin.com/" + m0[1] };

  const short = String(url || "").match(/https?:\/\/v\.douyin\.com\/[\w\-]+/);
  if (!short) return { ok: false, error: "没能从这段内容里找到抖音链接" };

  try {
    let cur = short[0];
    for (let i = 0; i < 6; i++) {
      const r = await fetch(cur, { headers: headers(), redirect: "manual" });
      const loc = r.headers.get("location");
      if (!loc) break;
      cur = new URL(loc, cur).toString();
      const m = cur.match(/live\.douyin\.com\/(\d{5,})/);
      if (m) return { ok: true, rid: m[1], url: "https://live.douyin.com/" + m[1] };
      if (!/v\.douyin\.com/.test(cur)) break;
    }
    return { ok: false, error: "短链跳转后没找到直播间，可在浏览器里打开短链再复制地址栏" };
  } catch (e) {
    return { ok: false, error: "展开短链失败：" + e.message };
  }
}

export default {
  async fetch(request) {
    const u = new URL(request.url);
    const path = u.pathname.replace(/\/+$/, "") || "/";

    if (request.method === "OPTIONS") return new Response(null, { status: 204, headers: CORS });
    if (request.method !== "GET") return json({ ok: false, error: "只支持 GET" }, 405);

    if (!originAllowed(request)) {
      return json({ ok: false, error: "origin not allowed" }, 403);
    }

    try {
      if (path === "/" || path === "/ping") {
        return json({ ok: true, service: "douyin-live-helper-worker", now: Date.now() });
      }

      if (path === "/room") {
        const rid = u.searchParams.get("rid") || "";
        return json(await fetchRoom(rid, !u.searchParams.get("fresh")));
      }

      if (path === "/batch") {
        const rids = (u.searchParams.get("rids") || "").split(",").map((s) => s.trim()).filter(Boolean).slice(0, 12);
        const fresh = !!u.searchParams.get("fresh");
        const out = {};
        for (const rid of rids) out[rid] = await fetchRoom(rid, !fresh);
        return json({ ok: true, data: out });
      }

      if (path === "/resolve") {
        return json(await resolve(u.searchParams.get("url") || ""));
      }

      return json({ ok: false, error: "未知路径：" + path }, 404);
    } catch (e) {
      return json({ ok: false, error: String((e && e.message) || e) }, 500);
    }
  },
};
