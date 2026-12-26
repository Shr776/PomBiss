# -*- coding: utf-8 -*-
"""
PomBiss Web Interface v7.2
- Full Playlist M3U Export (/m3u_all) + Single Feed M3U & HLS
- Instant QR Code modal for scanning 4:2:2 streams onto phone/tablet
- Fixed Android VLC intent + iOS VLC + Apple TV HLS + Universal VLC
- Live GitHub Feeds tab right inside mobile browser (/github)
- Safe HTML/JS escaping & dynamic storage path resolution
- Direct stream URLs with literal colons (VLC mobile/PC compatible)
"""
from __future__ import print_function
import os
import json
import threading
import socket
import ssl
try:
    from urllib import quote, unquote
except ImportError:
    from urllib.parse import quote, unquote
try:
    from urllib.request import Request, urlopen
except ImportError:
    from urllib2 import Request, urlopen

PORT = 8776
FEEDS_URL = "https://raw.githubusercontent.com/Shr776/PomBissFeeds/main/feeds.txt"
_running = False
_server_socket = None
_thread = None


def log_debug(msg):
    try:
        with open("/tmp/PomBiss_Web.log", "a") as f:
            f.write("[WebServer] %s\n" % msg)
    except Exception:
        pass


def _resolve_services_path():
    candidates = [
        "/media/hdd/PomBiss_services.json",
        "/media/usb/PomBiss_services.json",
        "/tmp/PomBiss_services.json",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return candidates[0]


def _to_text(val):
    if val is None:
        return u""
    if isinstance(val, bytes):
        return val.decode("utf-8", "ignore")
    return u"%s" % val


def _esc(val):
    return (
        _to_text(val)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def _stream_url(ip, ref):
    """Direct stream URL: first 10 service fields, colons NOT encoded.
    VLC on mobile/PC requires literal colons in the service reference path.
    """
    parts = str(ref).strip().split(":")
    if len(parts) < 10:
        return ""
    clean = ":".join(parts[:10]) + ":"
    return "http://%s:8001/%s" % (ip, clean)


def _android_vlc_intent(ip, raw_stream, m3u_url):
    """Chrome intent link; falls back to the M3U file if VLC is missing."""
    try:
        stream_tail = raw_stream.split("://", 1)[1]
    except Exception:
        return "#"
    fallback = quote("http://%s:%d%s" % (ip, PORT, m3u_url), safe="")
    return (
        "intent://%s#Intent;scheme=http;"
        "action=android.intent.action.VIEW;"
        "category=android.intent.category.BROWSABLE;"
        "package=org.videolan.vlc;type=video/*;"
        "S.browser_fallback_url=%s;end"
    ) % (stream_tail, fallback)


def get_receiver_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _load_services():
    path = _resolve_services_path()
    try:
        if os.path.exists(path):
            with open(path, "rb") as f:
                return json.loads(f.read().decode("utf-8", "ignore"))
    except Exception as e:
        log_debug("load_services error: %s" % str(e))
    return {}


def _fetch_github_feeds():
    try:
        req = Request(FEEDS_URL, headers={"User-Agent": "PomBiss-Web/7.2"})
        ctx = None
        if hasattr(ssl, "create_default_context"):
            try:
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            except Exception:
                ctx = None
        resp = urlopen(req, timeout=8, context=ctx) if ctx else urlopen(req, timeout=8)
        raw = resp.read()
        text = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else str(raw)
        rows = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split("=", 8)]
            while len(parts) < 9:
                parts.append("")
            fp = parts[0].split()
            freq_txt = "%s %s %s" % (
                fp[1] if len(fp) > 1 else "",
                fp[2] if len(fp) > 2 else "",
                fp[3] if len(fp) > 3 else "",
            )
            rows.append({
                "freq": freq_txt.strip(),
                "cw": parts[1],
                "title": parts[2],
                "sat": parts[3] or (fp[0] if fp else ""),
                "id": parts[5] or parts[4],
                "dt": parts[8],
                "ftype": "4:2:2" if "4:2:2" in line else "4:2:0",
            })
        rows.sort(key=lambda r: r["dt"], reverse=True)
        return rows
    except Exception as e:
        log_debug("github fetch error: %s" % str(e))
        return []


def generate_html(tab="scanned"):
    ip = get_receiver_ip()
    services = _load_services()
    html = """<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>PomBiss Web Panel v7.2</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        * { box-sizing: border-box; }
        body { background-color: #0b1120; color: #f8fafc; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif; margin: 0; padding: 16px; }
        .container { max-width: 900px; margin: 0 auto; }
        .header-box { background: linear-gradient(145deg, rgba(30,41,59,0.7), rgba(15,23,42,0.9)); border: 1px solid rgba(56,189,248,0.2); border-radius: 18px; padding: 22px; margin-bottom: 18px; text-align: center; box-shadow: 0 10px 30px rgba(0,0,0,0.4); }
        .brand { font-size: 32px; font-weight: 900; letter-spacing: 1px; background: linear-gradient(90deg, #00e676, #38bdf8, #ec4899); -webkit-background-clip: text; -webkit-text-fill-color: transparent; margin-bottom: 6px; }
        .dev { color: #a78bfa; font-size: 14px; margin-bottom: 12px; }
        .url-box { background: #020617; color: #fbbf24; padding: 8px 14px; border-radius: 8px; font-family: monospace; font-size: 14px; display: inline-block; border: 1px dashed #fbbf24; margin-top: 6px; }
        .channel { color: #38bdf8; text-decoration: none; font-weight: bold; }
        .tabs { display: flex; gap: 10px; margin-bottom: 16px; }
        .tab { flex: 1; text-align: center; padding: 12px; border-radius: 12px; background: #1e293b; color: #cbd5e1; text-decoration: none; font-weight: bold; border: 1px solid rgba(255,255,255,0.08); }
        .tab.active { background: #0284c7; color: #fff; border-color: #38bdf8; }
        .top-actions { display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 16px; }
        .search-input { flex: 2; min-width: 200px; padding: 11px 14px; border-radius: 10px; border: 1px solid #334155; background: #0f172a; color: #fff; font-size: 14px; }
        .btn-all { flex: 1; min-width: 180px; background: linear-gradient(90deg, #10b981, #059669); color: #fff; text-decoration: none; font-weight: bold; padding: 11px 16px; border-radius: 10px; text-align: center; font-size: 14px; }
        .card { background: rgba(30,41,59,0.55); border: 1px solid rgba(255,255,255,0.1); border-radius: 16px; padding: 18px; margin-bottom: 14px; box-shadow: 0 6px 20px rgba(0,0,0,0.25); }
        .card-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 6px; flex-wrap: wrap; }
        .title { color: #34d399; font-size: 18px; font-weight: bold; }
        .badge { background: #334155; color: #38bdf8; padding: 3px 9px; border-radius: 6px; font-size: 12px; font-weight: bold; }
        .badge-422 { background: #7c2d12; color: #fdba74; }
        .info { color: #94a3b8; font-size: 13.5px; margin-bottom: 12px; font-family: monospace; }
        .btn-group { display: flex; gap: 8px; flex-wrap: wrap; }
        .btn { flex: 1; text-align: center; padding: 9px 10px; border-radius: 8px; font-weight: bold; text-decoration: none; font-size: 12.5px; min-width: 105px; cursor: pointer; border: none; display: inline-flex; align-items: center; justify-content: center; }
        .btn-m3u { background: #2563eb; color: #fff; }
        .btn-copy { background: #e11d48; color: #fff; }
        .btn-android { background: #f59e0b; color: #000; }
        .btn-vlc-ios { background: #fb923c; color: #000; }
        .btn-apple { background: #f8fafc; color: #0f172a; }
        .btn-vlc-pc { background: #10b981; color: #022c22; }
        .btn-qr { background: #8b5cf6; color: #fff; }
        .no-feeds { text-align: center; color: #f87171; padding: 36px 20px; font-size: 16px; }
        #qrModal { display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.82); align-items: center; justify-content: center; z-index: 999; padding: 20px; }
        .qr-box { background: #1e293b; border: 1px solid #38bdf8; border-radius: 16px; padding: 22px; text-align: center; max-width: 340px; width: 100%%; }
        .qr-box img { background: #fff; padding: 10px; border-radius: 10px; width: 220px; height: 220px; margin: 12px auto; display: block; }
    </style>
</head>
<body>
<div class="container">
    <div class="header-box">
        <div class="brand">PomBiss Panel v10</div>
        <div class="dev">Developed by @Shr776  |  <a href="https://t.me/VuSolo" class="channel" target="_blank">@VuSolo</a></div>
        <div class="url-box">http://%s:%d</div>
    </div>
    <div class="tabs">
        <a href="/" class="tab %s">Scanned Receiver Streams (%d)</a>
        <a href="/github" class="tab %s">Live GitHub Feeds</a>
    </div>
""" % (
        _esc(ip),
        PORT,
        "active" if tab == "scanned" else "",
        len(services),
        "active" if tab == "github" else "",
    )
    if tab == "scanned":
        html += """
    <div class="top-actions">
        <input type="text" id="searchBox" onkeyup="filterCards()" class="search-input" placeholder="Search scanned feeds by name, satellite or frequency...">
        <a href="/m3u_all" class="btn-all" download="PomBiss_All_Feeds.m3u">Download All Feeds (.M3U)</a>
    </div>
"""
        if not services:
            html += "<div class='card no-feeds'>No scanned feeds yet.<br><br>Open PomBiss on your receiver and press <b>SCAN (OK/GREEN)</b> on any feed!</div>"
        else:
            for key, data in services.items():
                ref = str(data.get("service_ref", "")).strip()
                if not ref:
                    continue
                name = (
                    data.get("display_name", "").strip()
                    or data.get("feed_id", "").strip()
                    or data.get("name", key)
                )
                sat = data.get("sat", "") or data.get("position", "")
                freq = data.get("freq", "")
                pol = data.get("pol", "")
                sr = data.get("sr", "")
                cw = data.get("cw", "")
                enc_key = quote(str(key), safe="")
                raw_stream = _stream_url(ip, ref)
                if not raw_stream:
                    continue
                m3u_url = "/m3u?id=%s" % enc_key
                hls_url = "/hls?id=%s" % enc_key
                vlc_pc = "vlc://%s" % raw_stream
                vlc_ios = "vlc-x-callback://x-callback-url/stream?url=%s" % quote(raw_stream, safe="")
                android_intent = _android_vlc_intent(ip, raw_stream, m3u_url)
                html += """
    <div class="card feed-card">
        <div class="card-head">
            <div class="title">%s</div>
            <span class="badge">%s</span>
        </div>
        <div class="info">Freq: %s %s %s %s</div>
        <div class="btn-group">
            <a href="%s" class="btn btn-m3u" download="feed.m3u">M3U File</a>
            <button type="button" data-url="%s" onclick="copyDataUrl(this)" class="btn btn-copy">Copy Link</button>
            <a href="%s" class="btn btn-android">VLC Android</a>
            <a href="%s" class="btn btn-vlc-ios">VLC iOS</a>
            <a href="%s" class="btn btn-apple" target="_blank">Apple HLS</a>
            <a href="%s" class="btn btn-vlc-pc">VLC PC</a>
            <button type="button" data-url="%s" data-name="%s" onclick="showQR(this)" class="btn btn-qr">QR Code</button>
        </div>
    </div>
""" % (
                    _esc(name),
                    _esc(sat),
                    _esc(freq),
                    _esc(pol),
                    _esc(sr),
                    ("| CW: " + _esc(cw)) if cw else "",
                    _esc(m3u_url),
                    _esc(raw_stream),
                    _esc(android_intent),
                    _esc(vlc_ios),
                    _esc(hls_url),
                    _esc(vlc_pc),
                    _esc(raw_stream),
                    _esc(name),
                )
    else:
        gh_feeds = _fetch_github_feeds()
        html += """
    <div class="top-actions">
        <input type="text" id="searchBox" onkeyup="filterCards()" class="search-input" placeholder="Filter live GitHub feeds (satellite, event, 4:2:2, frequency)...">
    </div>
"""
        if not gh_feeds:
            html += "<div class='card no-feeds'>Could not load GitHub feeds right now. Check receiver internet connection.</div>"
        else:
            for item in gh_feeds:
                b_cls = "badge badge-422" if item["ftype"] == "4:2:2" else "badge"
                title = item["id"] or item["title"] or "Live Sports Feed"
                html += """
    <div class="card feed-card">
        <div class="card-head">
            <div class="title">%s</div>
            <span class="%s">%s | %s</span>
        </div>
        <div class="info"># %s<br>Freq: %s  |  CW: %s  |  %s</div>
        <div class="btn-group">
            <button type="button" data-url="%s" onclick="copyDataUrl(this)" class="btn btn-copy">Copy CW Key</button>
        </div>
    </div>
""" % (
                    _esc(title),
                    b_cls,
                    _esc(item["sat"]),
                    _esc(item["ftype"]),
                    _esc(item["title"]),
                    _esc(item["freq"]),
                    _esc(item["cw"]),
                    _esc(item["dt"]),
                    _esc(item["cw"]),
                )
    html += """
</div>
<div id="qrModal" onclick="closeQR()">
    <div class="qr-box" onclick="event.stopPropagation()">
        <div id="qrTitle" style="font-weight:bold;color:#34d399;margin-bottom:6px;">Stream QR</div>
        <div style="font-size:12px;color:#94a3b8;">Scan with phone camera to open stream</div>
        <img id="qrImg" src="" alt="QR Code">
        <div id="qrUrl" style="font-size:11px;color:#fbbf24;word-break:break-all;margin-bottom:12px;font-family:monospace;"></div>
        <button type="button" onclick="closeQR()" class="btn btn-copy" style="width:100%;">Close</button>
    </div>
</div>
<script>
function copyDataUrl(btn) {
    var text = btn.getAttribute("data-url") || "";
    if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text);
    } else {
        var inp = document.createElement("textarea");
        inp.value = text;
        document.body.appendChild(inp);
        inp.select();
        document.execCommand("copy");
        document.body.removeChild(inp);
    }
    var old = btn.innerText;
    btn.innerText = "Copied!";
    setTimeout(function(){ btn.innerText = old; }, 1500);
}
function filterCards() {
    var q = (document.getElementById("searchBox").value || "").toLowerCase();
    var cards = document.getElementsByClassName("feed-card");
    for (var i = 0; i < cards.length; i++) {
        var txt = cards[i].innerText.toLowerCase();
        cards[i].style.display = txt.indexOf(q) !== -1 ? "" : "none";
    }
}
function showQR(btn) {
    var url = btn.getAttribute("data-url") || "";
    var name = btn.getAttribute("data-name") || "Stream";
    document.getElementById("qrTitle").innerText = name;
    document.getElementById("qrUrl").innerText = url;
    document.getElementById("qrImg").src = "https://api.qrserver.com/v1/create-qr-code/?size=220x220&data=" + encodeURIComponent(url);
    document.getElementById("qrModal").style.display = "flex";
}
function closeQR() {
    document.getElementById("qrModal").style.display = "none";
}
</script>
</body>
</html>
"""
    return html
def generate_m3u(feed_id=None):
    ip = get_receiver_ip()
    services = _load_services()
    lines = ["#EXTM3U", "# PomBiss Web Playlist"]
    for key, data in services.items():
        if feed_id is not None and key != feed_id:
            continue
        ref = str(data.get("service_ref", "")).strip()
        if not ref:
            continue
        name = (
            data.get("display_name", "").strip()
            or data.get("feed_id", "").strip()
            or data.get("name", key)
        )
        safe_name = name.replace(",", " ").replace("\n", " ").replace("\r", " ")
        lines.append('#EXTINF:-1 group-title="PomBiss",%s' % safe_name)
        lines.append("#EXTVLCOPT:http-reconnect=true")
        lines.append("#EXTVLCOPT:network-caching=1000")
        stream = _stream_url(ip, ref)
        if stream:
            lines.append(stream)
    return "\n".join(lines) + "\n"


def generate_hls(feed_id):
    ip = get_receiver_ip()
    services = _load_services()
    if feed_id in services:
        ref = str(services[feed_id].get("service_ref", "")).strip()
        if ref:
            stream = _stream_url(ip, ref)
            if stream:
                return "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-STREAM-INF:BANDWIDTH=8000000\n%s\n" % stream
    return "#EXTM3U\n"


def _send_response(conn, status, content_type, body_str, extra_headers=""):
    body = body_str.encode("utf-8") if not isinstance(body_str, bytes) else body_str
    headers = (
        "HTTP/1.1 %s\r\n"
        "Content-Type: %s\r\n"
        "%s"
        "Connection: close\r\n"
        "Content-Length: %d\r\n\r\n"
    ) % (status, content_type, extra_headers, len(body))
    conn.sendall(headers.encode("utf-8") + body)


def _extract_query_id(request, prefix):
    try:
        part = request.split(prefix, 1)[1].split(" ", 1)[0].split("&", 1)[0]
        return unquote(part)
    except Exception:
        return ""


def _handle(conn):
    try:
        conn.settimeout(8.0)
        raw = b""
        while b"\r\n\r\n" not in raw and len(raw) < 16384:
            chunk = conn.recv(4096)
            if not chunk:
                break
            raw += chunk
        request = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else str(raw)
        if "GET /hls?id=" in request:
            fid = _extract_query_id(request, "GET /hls?id=")
            _send_response(conn, "200 OK", "application/vnd.apple.mpegurl", generate_hls(fid))
        elif "GET /m3u?id=" in request:
            fid = _extract_query_id(request, "GET /m3u?id=")
            _send_response(
                conn,
                "200 OK",
                "audio/x-mpegurl",
                generate_m3u(fid),
                'Content-Disposition: attachment; filename="pombiss_feed.m3u"\r\n',
            )
        elif "GET /m3u_all" in request:
            _send_response(
                conn,
                "200 OK",
                "audio/x-mpegurl",
                generate_m3u(None),
                'Content-Disposition: attachment; filename="PomBiss_All_Feeds.m3u"\r\n',
            )
        elif "GET /github" in request:
            _send_response(conn, "200 OK", "text/html; charset=utf-8", generate_html(tab="github"))
        elif "GET /favicon.ico" in request:
            _send_response(conn, "404 Not Found", "text/plain", "Not found")
        else:
            _send_response(conn, "200 OK", "text/html; charset=utf-8", generate_html(tab="scanned"))
    except Exception as e:
        log_debug("Handle error: %s" % str(e))
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _server_loop():
    global _running, _server_socket
    try:
        _server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        _server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _server_socket.bind(("0.0.0.0", PORT))
        _server_socket.listen(12)
        _server_socket.settimeout(1.0)
        log_debug("Web server started on port %d" % PORT)
        while _running:
            try:
                conn, _ = _server_socket.accept()
                t = threading.Thread(target=_handle, args=(conn,))
                t.daemon = True
                t.start()
            except socket.timeout:
                continue
            except Exception:
                if not _running:
                    break
                pass
    except Exception as e:
        log_debug("Server loop error: %s" % str(e))
        _running = False
    finally:
        try:
            if _server_socket:
                _server_socket.close()
        except Exception:
            pass


def start_server():
    global _running, _thread
    if _running:
        return
    _running = True
    _thread = threading.Thread(target=_server_loop)
    _thread.daemon = True
    _thread.start()    