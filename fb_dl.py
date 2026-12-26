"""
FB Video Downloader — Pure-Python Muxer (no ffmpeg)
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import mmap
import os
import re
import socket
import ssl
import struct
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET

PAGE_IP = "157.240.196.17"
WHATSAPP_IP = "157.240.196.60"
META_AI_IP = "157.240.0.35"
MAGIC_SNI = "v.whatsapp.net"

CDN_PATTERNS = ("scontent", "video-", "video.", "cdninstagram", "fbcdn")
CDN_HOST = "mmg.whatsapp.net"

MEDIA_IPS = [WHATSAPP_IP, "157.240.196.61", PAGE_IP, META_AI_IP]
MEDIA_HOSTS = [CDN_HOST, "pps.whatsapp.net", "media.whatsapp.net", "static.whatsapp.net"]

PROBE_BYTES = 128 * 1024
TAIL_PROBE_BYTES = 128 * 1024
STREAM_CHUNK = 131072
CRAWL_WORKERS = 8
PROBE_WORKERS = 16
MAX_PAGE_REDIRECTS = 8

AUDIO_TAGS = (b"mp4a", b"soun", b"Opus", b"ac-3", b"ec-3", b"alac", b"samr", b"enca")

IPHONE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
)
DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)
ANDROID_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Mobile Safari/604.1"
)

GENERIC_TITLE_MARKERS = (
    "استكشاف مقاطع فيديو رائجة", "تسجيل الدخول", "log in",
    "error", "خطأ", "facebook",
)
STATIC_ASSET_MARKERS = (
    "static.xx.fbcdn.net", "static.fbcdn.net",
    "/rsrc.php/", ".js", ".css", "__comet_req",
)


def log(msg):
    print(msg, flush=True)


def sanitize(name, max_len=80):
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", name).strip(" ._")
    return cleaned[:max_len].strip() or "fb_video"


def is_generic_title(title):
    t = (title or "").strip().lower()
    if not t or t == "fb_video":
        return True
    return any(m in t for m in GENERIC_TITLE_MARKERS)


def needs_cdn_rewrite(host):
    return any(k in (host or "").lower() for k in CDN_PATTERNS)


def is_audio_or_dash_only_url(url):
    low = url.lower()
    if any(k in low for k in (
        "dash_audio", "audio_only", 'mime_type":"audio',
        'codecs="mp4a', "codecs=mp4a", 'codecs="opus', "codecs=opus",
        "ec3", "ac3", ".mpd", "dash_init", "bytestart=", "dash_video", "video_only",
    )):
        return True
    if re.search(r"(?:^|[/?&=_-])(audio|mp4a|aac|opus)(?:[/?&=._-]|$)", low):
        return True
    return False


def is_static_asset_url(url):
    low = (url or "").lower()
    if any(k in low for k in STATIC_ASSET_MARKERS):
        return True
    path_only = low.split("?", 1)[0]
    return path_only.endswith((
        ".js", ".css", ".png", ".jpg", ".jpeg", ".webp",
        ".gif", ".svg", ".ico", ".woff2",
    ))


def is_login_or_page_url(url):
    low = (url or "").lower()
    if "/login" in low or "checkpoint" in low:
        return True
    p = urllib.parse.urlparse(low)
    if p.netloc.endswith("facebook.com") and not needs_cdn_rewrite(p.netloc):
        return True
    return False


def open_tls(ip, sni=MAGIC_SNI, timeout=5.0):
    raw = socket.create_connection((ip, 443), timeout=min(3.0, timeout))
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.set_alpn_protocols(["http/1.1"])
    except Exception:
        pass
    tls = ctx.wrap_socket(raw, server_hostname=sni)
    tls.settimeout(timeout)
    return tls


def decode_chunked_all(body):
    out = bytearray()
    buf = body
    while True:
        crlf = buf.find(b"\r\n")
        if crlf == -1:
            out.extend(buf); break
        try:
            sz = int(buf[:crlf].split(b";", 1)[0].strip(), 16)
        except ValueError:
            out.extend(buf); break
        buf = buf[crlf + 2:]
        if sz == 0:
            break
        if len(buf) < sz:
            out.extend(buf); break
        out.extend(buf[:sz])
        buf = buf[sz + 2:] if buf[sz:sz + 2] == b"\r\n" else buf[sz:]
    return bytes(out)


def decode_fb_text(txt):
    clean = txt.replace("\\/", "/").replace("&amp;", "&")
    clean = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), clean)
    clean = (clean.replace("%2F", "/").replace("%3A", ":")
             .replace("%3F", "?").replace("%3D", "=").replace("%26", "&"))
    return clean


def fetch_once(host, path, ua):
    tls = None
    try:
        tls = open_tls(PAGE_IP, MAGIC_SNI, timeout=5.0)
        req = (
            f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUser-Agent: {ua}\r\n"
            f"Accept: text/html,*/*\r\nAccept-Language: ar,en;q=0.9\r\n"
            f"Accept-Encoding: identity\r\nConnection: close\r\n\r\n"
        ).encode("latin-1", errors="ignore")
        tls.sendall(req)
        chunks = []
        while True:
            try:
                buf = tls.recv(131072)
                if not buf:
                    break
                chunks.append(buf)
            except socket.timeout:
                break
    except (OSError, ssl.SSLError):
        return 0, {}, "fb_video", ""
    finally:
        if tls:
            try: tls.close()
            except Exception: pass
    blob = b"".join(chunks)
    if b"\r\n\r\n" not in blob:
        return 0, {}, "fb_video", ""
    head_b, body_b = blob.split(b"\r\n\r\n", 1)
    hlines = head_b.decode("latin-1", errors="ignore").splitlines()
    try:
        status = int(hlines[0].split(" ", 2)[1])
    except Exception:
        status = 0
    hdrs = {}
    for ln in hlines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            hdrs[k.strip().lower()] = v.strip()
    if "chunked" in hdrs.get("transfer-encoding", "").lower():
        body_b = decode_chunked_all(body_b)
    txt = body_b.decode("utf-8", errors="ignore")
    clean = decode_fb_text(txt)
    tm = re.search(r"<title[^>]*>(.*?)</title>", clean, re.IGNORECASE | re.DOTALL)
    title = tm.group(1).strip() if tm and tm.group(1).strip() else "fb_video"
    return status, hdrs, title, clean


def score_quality(url):
    low = url.lower()
    tier = 0
    if any(k in low for k in ("4k", "2160p", "uhd", "original", "source", "raw")): tier += 1600
    if any(k in low for k in ("1440p", "qhd", "2k")): tier += 1300
    if any(k in low for k in ("1080p", "fhd", "browser_native_hd_url", "hd_src")): tier += 1100
    if any(k in low for k in ("_hd", "quality_hd", "hq")): tier += 650
    if "/m366/" in low or "/m72/" in low or "/m112/" in low: tier += 450
    if "/m412/" in low: tier -= 900
    res = 0
    for m in re.finditer(r"(?:^|[^0-9])(4320|2160|1440|1080|720|540|480|360|240)(?:p|x|[^0-9]|$)", low):
        res = max(res, int(m.group(1)))
    br = 0
    for pat in (r"bitrate=(\d+)", r"vbr=(\d+)", r"abr=(\d+)"):
        m = re.search(pat, low)
        if m: br = max(br, int(m.group(1)))
    return (tier + res, br)


def extract_dash_audio_urls(html_clean, limit=8):
    urls = []
    seen = set()
    for m in re.finditer(r'<MPD[\s>][\s\S]*?</MPD>', html_clean, flags=re.IGNORECASE):
        mpd = m.group(0)
        try:
            root = ET.fromstring(mpd)
        except Exception:
            continue
        for aset in root.iter():
            tag = aset.tag.split('}')[-1] if '}' in aset.tag else aset.tag
            if tag != 'AdaptationSet':
                continue
            mime = (aset.get('mimeType') or aset.get('contentType') or '').lower()
            if 'audio' not in mime:
                continue
            for rep in aset.iter():
                rtag = rep.tag.split('}')[-1] if '}' in rep.tag else rep.tag
                if rtag != 'Representation':
                    continue
                for child in rep:
                    ctag = child.tag.split('}')[-1] if '}' in child.tag else child.tag
                    if ctag == 'BaseURL' and child.text:
                        u = child.text.strip()
                        if u.startswith('http') and u not in seen:
                            seen.add(u); urls.append(u)
                            if len(urls) >= limit: return urls
    return urls


def extract_audio_urls(html_clean, limit=16):
    found = []
    seen = set()
    for u in extract_dash_audio_urls(html_clean, limit=limit):
        if u not in seen:
            seen.add(u); found.append(u)
    for u in re.findall(r"https?://[^\s\"'<>\\)}\]]+", html_clean):
        u_clean = u.replace("\\/", "/").replace("&amp;", "&").strip().rstrip(",;")
        low = u_clean.lower()
        if is_static_asset_url(low) or is_login_or_page_url(low):
            continue
        if needs_cdn_rewrite(low) and any(k in low for k in ("audio", "mp4a", "aac", "opus", "dash_audio")):
            if u_clean not in seen:
                seen.add(u_clean); found.append(u_clean)
                if len(found) >= limit: break
    return found[:limit]


def extract_muxed_video_urls(html_clean):
    found = {}
    seen = set()

    def add_url(u, bonus=0, is_prog=False):
        u = u.replace("\\/", "/").replace("&amp;", "&").strip().rstrip(",;")
        if not u.startswith("http"): return
        if is_static_asset_url(u) or is_login_or_page_url(u): return
        if is_audio_or_dash_only_url(u): return
        if u in seen:
            ob, op = found.get(u, (bonus, is_prog))
            found[u] = (max(ob, bonus), op or is_prog)
            return
        seen.add(u); found[u] = (bonus, is_prog)

    for pat, bonus in [
        (r'"browser_native_hd_url"\s*:\s*"([^"]+)"', 900),
        (r'"playable_url_quality_hd"\s*:\s*"([^"]+)"', 880),
        (r'"preferred_playable_url"\s*:\s*"([^"]+)"', 870),
        (r'"hd_src"\s*:\s*"([^"]+)"', 860),
        (r'"browser_native_sd_url"\s*:\s*"([^"]+)"', 550),
        (r'"sd_src"\s*:\s*"([^"]+)"', 530),
        (r'"playable_url"\s*:\s*"([^"]+)"', 500),
    ]:
        for m in re.finditer(pat, html_clean):
            cand = m.group(1)
            if needs_cdn_rewrite(cand) or ".mp4" in cand.lower():
                add_url(cand, bonus=bonus, is_prog=True)

    for pat, bonus in [
        (r'"base_url"\s*:\s*"([^"]+)"', 200),
        (r'"(?:video_url|playable_url_hd)"\s*:\s*"([^"]+)"', 150),
    ]:
        for m in re.finditer(pat, html_clean):
            cand = m.group(1)
            if needs_cdn_rewrite(cand) or ".mp4" in cand.lower():
                add_url(cand, bonus=bonus, is_prog=False)

    for u in re.findall(r"https?://[^\s\"'<>\\)}\]]+", html_clean):
        low = u.lower()
        if is_static_asset_url(low) or is_login_or_page_url(low): continue
        if needs_cdn_rewrite(low) and (".mp4" in low or "/o1/v/" in low or "video" in low):
            add_url(u, bonus=0, is_prog=False)

    items = []
    for u, (b, p) in found.items():
        q = score_quality(u)
        items.append((b + q[0], q[1], u, b, p))
    items.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [(u, b, p) for _, _, u, b, p in items]


def extract_canonical_paths(html_clean):
    paths = []
    for pat in (
        r'rel=["\']canonical["\'][^>]*href=["\']([^"\']+)["\']',
        r'property=["\']og:url["\'][^>]*content=["\']([^"\']+)["\']',
    ):
        for m in re.findall(pat, html_clean, flags=re.IGNORECASE):
            p = m if m.startswith("/") else urllib.parse.urlparse(m).path
            if p and p not in paths:
                paths.append(p)
    return paths[:6]


def extract_video_id(url):
    for pat in (
        r"/reel/(\d+)", r"/watch/\?v=(\d+)", r"/permalink/(\d+)",
        r"/video\.php\?v=(\d+)", r"/share/[rv]/([A-Za-z0-9._-]+)",
    ):
        m = re.search(pat, url)
        if m: return m.group(1)
    return str(int(time.time()))


def _crawl_host(start_host, start_path, ua):
    host, path = start_host, start_path
    title = "fb_video"
    video_map = {}
    audio_urls = []
    visited = set()
    for _ in range(MAX_PAGE_REDIRECTS):
        key = (host.lower(), path)
        if key in visited: break
        visited.add(key)
        st, hdrs, t, clean = fetch_once(host, path, ua)
        loc = hdrs.get("location", "")
        if st in (0, 400): break
        if not is_generic_title(t): title = t
        if clean:
            for u, b, p in extract_muxed_video_urls(clean):
                old = video_map.get(u)
                if old:
                    video_map[u] = (max(old[0], b), old[1] or p)
                else:
                    video_map[u] = (b, p)
            for au in extract_audio_urls(clean, 12):
                if au not in audio_urls:
                    audio_urls.append(au)
        if st in (301, 302, 303, 307, 308) and loc:
            joined = urllib.parse.urljoin(f"https://{host}{path}", loc)
            lp = urllib.parse.urlparse(joined)
            if "/login.php" in lp.path or "checkpoint" in lp.path: break
            host = lp.netloc or host
            path = (lp.path or "/") + (f"?{lp.query}" if lp.query else "")
        else:
            break
    items = []
    for u, (b, p) in video_map.items():
        q = score_quality(u)
        items.append((b + q[0], q[1], u, b, p))
    items.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return title, [(u, b, p) for _, _, u, b, p in items], audio_urls


def fetch_urls_best(url):
    parsed = urllib.parse.urlparse(url)
    base_host = (parsed.netloc or "www.facebook.com").lower()
    if base_host == "web.facebook.com": base_host = "www.facebook.com"
    base_path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    paths = [base_path]
    q_pairs = [(k, v) for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
               if k.lower() not in ("mibextid", "rdid", "share_url")]
    if q_pairs:
        clean_path = (parsed.path or "/") + "?" + urllib.parse.urlencode(q_pairs)
        if clean_path not in paths: paths.append(clean_path)
    hosts = ["m.facebook.com", "www.facebook.com"]
    if base_host not in hosts: hosts.insert(0, base_host)

    best_title = "fb_video"
    video_map = {}
    audio_urls = []
    tasks = [(h, p, ua) for ua in (IPHONE_UA, DESKTOP_UA, ANDROID_UA)
             for h in hosts for p in paths]
    with ThreadPoolExecutor(max_workers=CRAWL_WORKERS) as pool:
        futs = [pool.submit(_crawl_host, h, p, ua) for h, p, ua in tasks]
        for fut in as_completed(futs):
            try:
                t, vlist, auds = fut.result()
            except Exception:
                continue
            if not is_generic_title(t): best_title = t
            for u, b, p in vlist:
                old = video_map.get(u)
                if old: video_map[u] = (max(old[0], b), old[1] or p)
                else: video_map[u] = (b, p)
            for au in auds:
                if au not in audio_urls and len(audio_urls) < 20:
                    audio_urls.append(au)

    items = []
    for u, (b, p) in video_map.items():
        q = score_quality(u)
        items.append((b + q[0], q[1], u, b, p))
    items.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return best_title, [(u, b, p) for _, _, u, b, p in items], audio_urls


def parse_total_size(hdrs, status_code):
    cr = hdrs.get("content-range", "")
    m = re.search(r"/(\d+)\s*$", cr)
    if m: return int(m.group(1))
    if status_code == 200 and "content-length" in hdrs:
        try: return int(hdrs["content-length"])
        except: pass
    return None


def is_valid_video_head(hdrs, status_code, body_b):
    ct = hdrs.get("content-type", "?").lower()
    if status_code == 200 and ("html" in ct or not body_b):
        return False, ct
    if len(body_b) >= 12:
        if body_b[4:8] in (b"ftyp", b"mdat", b"moov") or body_b[:4] == b"\x1a\x45\xdf\xa3":
            return True, ct
        return False, ct
    return True, ct


def has_audio_in_sample(body_b):
    return bool(body_b) and any(t in body_b for t in AUDIO_TAGS)


def has_video_in_sample(body_b):
    return bool(body_b) and any(t in body_b for t in (b"avc1", b"hvc1", b"hev1", b"vp09", b"av01", b"vide"))


def _request_range_once(media_ip, media_host, path, start, end, timeout=5.0):
    tls = None
    try:
        tls = open_tls(media_ip, MAGIC_SNI, timeout=timeout)
        req = (
            f"GET {path} HTTP/1.1\r\nHost: {media_host}\r\nUser-Agent: {IPHONE_UA}\r\n"
            f"Referer: https://web.whatsapp.com/\r\nAccept: */*\r\n"
            f"Accept-Encoding: identity\r\nRange: bytes={start}-{end}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("latin-1", errors="ignore")
        tls.sendall(req)
        chunks = []
        while True:
            try:
                buf = tls.recv(65536)
                if not buf: break
                chunks.append(buf)
            except socket.timeout: break
    except (OSError, ssl.SSLError):
        return 0, {}, b""
    finally:
        if tls:
            try: tls.close()
            except Exception: pass
    blob = b"".join(chunks)
    if b"\r\n\r\n" not in blob: return 0, {}, b""
    head_b, body_b = blob.split(b"\r\n\r\n", 1)
    hlines = head_b.decode("latin-1", errors="ignore").splitlines()
    try: code = int(hlines[0].split(" ", 2)[1])
    except: code = 0
    hdrs = {}
    for ln in hlines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            hdrs[k.strip().lower()] = v.strip()
    if "chunked" in hdrs.get("transfer-encoding", "").lower():
        body_b = decode_chunked_all(body_b)
    return code, hdrs, body_b


def probe_muxed_url(media_url, is_progressive, fast_only=True, allow_video_only=False):
    parsed = urllib.parse.urlparse(media_url)
    orig_host = parsed.netloc or CDN_HOST
    path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    hosts = [MEDIA_HOSTS[0]] if fast_only else (MEDIA_HOSTS + ([orig_host] if orig_host not in MEDIA_HOSTS else []))
    ips = [MEDIA_IPS[0]] if fast_only else MEDIA_IPS
    for h in hosts:
        for ip in ips:
            st, hdrs, body = _request_range_once(ip, h, path, 0, PROBE_BYTES - 1, timeout=6.0)
            if st not in (200, 206) or not body:
                continue
            ok, ct = is_valid_video_head(hdrs, st, body)
            if not ok: continue
            has_video = has_video_in_sample(body)
            total = parse_total_size(hdrs, st) or len(body)
            verified_audio = has_audio_in_sample(body)
            if not verified_audio and total > PROBE_BYTES:
                tail_start = max(0, total - TAIL_PROBE_BYTES)
                st2, _, tb = _request_range_once(ip, h, path, tail_start, total - 1, timeout=6.0)
                if st2 in (200, 206) and tb and has_audio_in_sample(tb):
                    verified_audio = True
            if not allow_video_only:
                if not has_video and not is_progressive: continue
                if not verified_audio and not is_progressive: continue
            is_audio_only = bool(verified_audio and not has_video)
            return {
                "media_ip": ip, "media_host": h, "resolved_path": path,
                "status": st, "ct": ct, "total_size": total,
                "head": body, "verified_audio": verified_audio,
                "has_video": has_video, "is_progressive": is_progressive,
                "is_audio_only": is_audio_only,
            }
    return None


def probe_muxed_parallel(video_candidates, allow_video_only=False):
    unique_map = {}
    for u, b, p in video_candidates:
        if is_static_asset_url(u) or is_login_or_page_url(u):
            continue
        if u not in unique_map:
            unique_map[u] = (b, p)
        else:
            ob, op = unique_map[u]
            unique_map[u] = (max(ob, b), op or p)
    items = [(u, b, p) for u, (b, p) in unique_map.items()]
    if not items: return []
    found = []
    lock = threading.Lock()
    def run(u, b, p):
        res = probe_muxed_url(u, p, fast_only=True, allow_video_only=allow_video_only)
        if res:
            with lock:
                found.append((u, b, p, res))
    with ThreadPoolExecutor(max_workers=PROBE_WORKERS) as pool:
        futs = [pool.submit(run, u, b, p) for u, b, p in items]
        for f in as_completed(futs):
            try: f.result()
            except: pass
    return found


def probe_audio_urls(audio_urls):
    if not audio_urls: return []
    unique = list(dict.fromkeys(audio_urls))
    results = []
    lock = threading.Lock()
    def one(u):
        res = probe_muxed_url(u, is_progressive=False, fast_only=True, allow_video_only=True)
        if res and res["total_size"] > 0 and res.get("verified_audio"):
            with lock:
                results.append((res["total_size"], u, res))
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(one, u) for u in unique[:12]]
        for f in as_completed(futs):
            try: f.result()
            except: pass
    results.sort(key=lambda x: x[0], reverse=True)
    return results


def download_with_probe(media_url, probe_data, out_file, progress_cb=None):
    ip = probe_data["media_ip"]
    host = probe_data["media_host"]
    total = probe_data["total_size"]
    body_b = probe_data["head"]
    path = probe_data.get("resolved_path") or (
        (urllib.parse.urlparse(media_url).path or "/") +
        (f"?{urllib.parse.urlparse(media_url).query}" if urllib.parse.urlparse(media_url).query else "")
    )
    part_file = out_file + ".part"
    if probe_data["status"] == 200 and total <= len(body_b):
        with open(out_file, "wb") as f: f.write(body_b)
        if progress_cb: progress_cb(len(body_b), total)
        return True

    offset = 0
    if os.path.isfile(part_file) and os.path.getsize(part_file) > 0:
        offset = os.path.getsize(part_file)
        if total and offset >= total:
            os.replace(part_file, out_file)
            if progress_cb: progress_cb(total, total)
            return True
    else:
        with open(part_file, "wb") as f: f.write(body_b)
        offset = len(body_b)

    endpoints = [(ip, host)]
    for h in MEDIA_HOSTS:
        for i in MEDIA_IPS:
            ep = (i, h)
            if ep not in endpoints: endpoints.append(ep)

    ep_idx = 0
    no_progress = 0
    while True:
        if total is not None and offset >= total:
            break
        cur_ip, cur_host = endpoints[ep_idx % len(endpoints)]
        ep_idx += 1
        before = offset
        tls = None
        try:
            tls = open_tls(cur_ip, MAGIC_SNI, timeout=15.0)
            range_hdr = f"bytes={offset}-{total - 1}" if total is not None else f"bytes={offset}-"
            req = (
                f"GET {path} HTTP/1.1\r\nHost: {cur_host}\r\nUser-Agent: {IPHONE_UA}\r\n"
                f"Referer: https://web.whatsapp.com/\r\nAccept: */*\r\n"
                f"Accept-Encoding: identity\r\nRange: {range_hdr}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("latin-1", errors="ignore")
            tls.sendall(req)
            head_blob = b""
            while b"\r\n\r\n" not in head_blob and len(head_blob) < 65536:
                b1 = tls.recv(4096)
                if not b1: break
                head_blob += b1
            if b"\r\n\r\n" not in head_blob:
                raise OSError("no headers")
            hb, rest = head_blob.split(b"\r\n\r\n", 1)
            lines = hb.decode("latin-1", errors="ignore").splitlines()
            st = int(lines[0].split(" ", 2)[1]) if len(lines[0].split(" ", 2)) >= 2 else 0
            if st not in (200, 206):
                raise OSError(f"http {st}")
            hdrs = {k.strip().lower(): v.strip() for ln in lines[1:] if ":" in ln for k, v in [ln.split(":", 1)]}
            if total is None:
                mc = re.search(r"/(\d+)\s*$", hdrs.get("content-range", ""))
                if mc: total = int(mc.group(1))
            mode = "wb" if st == 200 else "ab"
            offset = 0 if st == 200 else offset
            with open(part_file, mode) as f:
                if rest:
                    f.write(rest); offset += len(rest)
                    if progress_cb: progress_cb(offset, total or offset)
                while True:
                    if total is not None and offset >= total: break
                    try: data = tls.recv(STREAM_CHUNK)
                    except (socket.timeout, OSError, ssl.SSLError): break
                    if not data: break
                    f.write(data); offset += len(data)
                    if progress_cb:
                        try: progress_cb(offset, total or offset)
                        except: pass
        except Exception:
            pass
        finally:
            if tls:
                try: tls.close()
                except: pass
        if offset == before:
            no_progress += 1
            if no_progress >= len(endpoints) * 2:
                return False
            time.sleep(0.3)
        else:
            no_progress = 0

    if total is None or offset >= total:
        os.replace(part_file, out_file)
        return True
    return False


# ═══════════════════════════════════════════════════════════════════
# MP4 box helpers
# ═══════════════════════════════════════════════════════════════════

def make_box(typ, payload):
    size = len(payload) + 8
    if size <= 0xFFFFFFFF:
        return struct.pack(">I", size) + typ + payload
    return struct.pack(">I", 1) + typ + struct.pack(">Q", len(payload) + 16) + payload


def parse_box_header_range(data, off, end):
    if off + 8 > end: return None
    size = struct.unpack(">I", data[off:off+4])[0]
    typ = data[off+4:off+8]
    hlen = 8
    if size == 1:
        if off + 16 > end: return None
        size = struct.unpack(">Q", data[off+8:off+16])[0]; hlen = 16
    elif size == 0:
        size = end - off
    if size < hlen or off + size > end: return None
    return size, typ, hlen


def parse_boxes_range(data, start=0, end=None):
    if end is None: end = len(data)
    off, res = start, []
    while off + 8 <= end:
        hdr = parse_box_header_range(data, off, end)
        if not hdr: break
        size, typ, hlen = hdr
        res.append((typ, off, size, hlen))
        off += size
    return res


def scan_top_boxes(path):
    fsize = os.path.getsize(path)
    boxes = []
    with open(path, "rb") as f:
        off = 0
        while off + 8 <= fsize:
            f.seek(off); hdr = f.read(16)
            if len(hdr) < 8: break
            size = struct.unpack(">I", hdr[:4])[0]
            typ = hdr[4:8]; hlen = 8
            if size == 1:
                if len(hdr) < 16: break
                size = struct.unpack(">Q", hdr[8:16])[0]; hlen = 16
            elif size == 0:
                size = fsize - off
            if size < hlen or off + size > fsize: break
            boxes.append({'typ': typ, 'offset': off, 'size': size, 'hlen': hlen,
                          'payload_offset': off + hlen, 'payload_size': size - hlen})
            off += size
    return boxes


def get_trak_handler_and_timescale(trak):
    handler = None; timescale = 1
    for typ, off, size, hlen in parse_boxes_range(trak):
        if typ == b'mdia':
            for t2, o2, s2, h2 in parse_boxes_range(trak, off + hlen, off + size):
                p = o2 + h2
                if t2 == b'hdlr' and p + 12 <= o2 + s2:
                    handler = trak[p+8:p+12]
                elif t2 == b'mdhd':
                    ver = trak[p]
                    if ver == 1:
                        timescale = struct.unpack(">I", trak[p+20:p+24])[0]
                    else:
                        timescale = struct.unpack(">I", trak[p+12:p+16])[0]
    return handler, timescale


def count_audio_tracks(path):
    try:
        cnt = 0
        for b in scan_top_boxes(path):
            if b['typ'] != b'moov': continue
            with open(path, 'rb') as f:
                f.seek(b['payload_offset']); moov = f.read(b['payload_size'])
            for typ, off, size, hlen in parse_boxes_range(moov):
                if typ == b'trak':
                    h, _ = get_trak_handler_and_timescale(moov[off:off+size])
                    if h == b'soun': cnt += 1
        return cnt
    except Exception:
        return 0


def has_moof(path):
    for b in scan_top_boxes(path):
        if b['typ'] == b'moof': return True
    return False


def parse_tfhd(payload):
    vf = struct.unpack(">I", payload[:4])[0]
    flags = vf & 0xFFFFFF
    pos = 4
    tid = struct.unpack(">I", payload[pos:pos+4])[0]; pos += 4
    bdo = None; sdi = None; ddur = None; dsize = None; dflags = None
    if flags & 0x000001: bdo = struct.unpack(">Q", payload[pos:pos+8])[0]; pos += 8
    if flags & 0x000002: sdi = struct.unpack(">I", payload[pos:pos+4])[0]; pos += 4
    if flags & 0x000008: ddur = struct.unpack(">I", payload[pos:pos+4])[0]; pos += 4
    if flags & 0x000010: dsize = struct.unpack(">I", payload[pos:pos+4])[0]; pos += 4
    if flags & 0x000020: dflags = struct.unpack(">I", payload[pos:pos+4])[0]; pos += 4
    return {'version': payload[0], 'flags': flags, 'track_id': tid,
            'base_data_offset': bdo, 'sample_desc_idx': sdi,
            'default_dur': ddur, 'default_size': dsize, 'default_flags': dflags}


def build_tfhd(orig, track_id_override=None):
    flags = orig['flags']
    nf = (flags & ~0x000001) | 0x020000
    p = bytearray()
    p.extend(struct.pack(">I", (orig['version'] << 24) | nf))
    tid = track_id_override if track_id_override is not None else orig['track_id']
    p.extend(struct.pack(">I", tid))
    if nf & 0x000002: p.extend(struct.pack(">I", orig['sample_desc_idx']))
    if nf & 0x000008: p.extend(struct.pack(">I", orig['default_dur']))
    if nf & 0x000010: p.extend(struct.pack(">I", orig['default_size']))
    if nf & 0x000020: p.extend(struct.pack(">I", orig['default_flags']))
    return make_box(b'tfhd', bytes(p))


def parse_trun(payload):
    vf = struct.unpack(">I", payload[:4])[0]
    ver = vf >> 24
    flags = vf & 0xFFFFFF
    pos = 4
    sc = struct.unpack(">I", payload[pos:pos+4])[0]; pos += 4
    do = None; fsf = None
    if flags & 0x000001: do = struct.unpack(">i", payload[pos:pos+4])[0]; pos += 4
    if flags & 0x000004: fsf = struct.unpack(">I", payload[pos:pos+4])[0]; pos += 4
    es = 0
    if flags & 0x000100: es += 4
    if flags & 0x000200: es += 4
    if flags & 0x000400: es += 4
    if flags & 0x000800: es += 4
    eb = payload[pos:pos + sc * es]
    return {'version': ver, 'flags': flags, 'sample_count': sc,
            'data_offset': do, 'first_sample_flags': fsf,
            'entries_bytes': eb, 'entry_size': es}


def build_trun(orig, data_offset=0):
    flags = orig['flags'] | 0x000001
    ver = orig['version']
    p = bytearray()
    p.extend(struct.pack(">I", (ver << 24) | flags))
    p.extend(struct.pack(">I", orig['sample_count']))
    p.extend(struct.pack(">i", data_offset))
    if flags & 0x000004: p.extend(struct.pack(">I", orig['first_sample_flags']))
    p.extend(orig['entries_bytes'])
    return make_box(b'trun', bytes(p))


def trun_sample_bytes(tr, dsize):
    if tr['flags'] & 0x000200:
        off = 0
        if tr['flags'] & 0x000100: off += 4
        total = 0; pos = off
        for _ in range(tr['sample_count']):
            total += struct.unpack(">I", tr['entries_bytes'][pos:pos+4])[0]
            pos += tr['entry_size']
        return total
    if dsize is not None: return dsize * tr['sample_count']
    return 0


def trun_duration_sum(tr, tfhd):
    if tr['flags'] & 0x000100:
        total = 0; pos = 0
        for _ in range(tr['sample_count']):
            total += struct.unpack(">I", tr['entries_bytes'][pos:pos+4])[0]
            pos += tr['entry_size']
        return total
    if tfhd.get('default_dur') is not None:
        return tfhd['default_dur'] * tr['sample_count']
    return 0


def parse_tfdt(payload):
    ver = payload[0]
    if ver == 1: return struct.unpack(">Q", payload[4:12])[0]
    return struct.unpack(">I", payload[4:8])[0]


def rebuild_moof(moof_bytes, orig_moof_offset, orig_mdat_payload_offset, track_id_override, seq_num):
    boxes = list(parse_boxes_range(moof_bytes))
    trafs_out = []
    for typ, off, size, hlen in boxes:
        if typ == b'traf':
            tp = moof_bytes[off+hlen:off+size]
            tfhd = None; tfdt = None; truns = []
            for t2, o2, s2, h2 in parse_boxes_range(tp):
                child = tp[o2+h2:o2+s2]
                if t2 == b'tfhd': tfhd = parse_tfhd(child)
                elif t2 == b'tfdt': tfdt = child
                elif t2 == b'trun': truns.append(parse_trun(child))
            if not tfhd: continue
            ntfhd = build_tfhd(tfhd, track_id_override)
            base = tfhd['base_data_offset'] if tfhd['base_data_offset'] is not None else orig_moof_offset
            rel_offsets = []; cum = 0
            for tr in truns:
                if tr['data_offset'] is not None:
                    if orig_mdat_payload_offset is not None:
                        abs_start = base + tr['data_offset']
                        rel = abs_start - orig_mdat_payload_offset
                    else:
                        rel = tr['data_offset'] - (len(moof_bytes) + 8)
                else:
                    rel = cum
                if rel < 0: rel = 0
                rel_offsets.append(rel)
                cum = rel + trun_sample_bytes(tr, tfhd.get('default_size'))
            tfdt_b = make_box(b'tfdt', tfdt) if tfdt else b''
            trafs_out.append({'tfhd': ntfhd, 'tfdt': tfdt_b,
                              'truns_orig': truns, 'rel_offsets': rel_offsets})
    trafs_first = []
    for t in trafs_out:
        trb = [build_trun(o, 0) for o in t['truns_orig']]
        tp = t['tfhd'] + t['tfdt'] + b''.join(trb)
        trafs_first.append(make_box(b'traf', tp))
    mfhd = make_box(b'mfhd', struct.pack(">II", 0, seq_num))
    moof_body = mfhd + b''.join(trafs_first)
    moof_size = 8 + len(moof_body)
    trafs_final = []
    for t in trafs_out:
        trb = []
        for orig, rel in zip(t['truns_orig'], t['rel_offsets']):
            trb.append(build_trun(orig, moof_size + 8 + rel))
        tp = t['tfhd'] + t['tfdt'] + b''.join(trb)
        trafs_final.append(make_box(b'traf', tp))
    return make_box(b'moof', mfhd + b''.join(trafs_final))


class FMP4FileSource:
    def __init__(self, path):
        self.path = path
        self.fsize = os.path.getsize(path)
        self.ftyp = None
        self.moov_payload = None
        self.mvhd_payload = None
        self.traks = []
        self.trexs = []
        self.moov_end_offset = 0
        self._scan_moov()
        self._iter_off = self.moov_end_offset

    def _scan_moov(self):
        for b in scan_top_boxes(self.path):
            if b['typ'] == b'ftyp':
                with open(self.path, 'rb') as f:
                    f.seek(b['offset']); self.ftyp = f.read(b['size'])
            elif b['typ'] == b'moov':
                with open(self.path, 'rb') as f:
                    f.seek(b['payload_offset']); self.moov_payload = f.read(b['payload_size'])
                self.moov_end_offset = b['offset'] + b['size']
                self._parse_moov(self.moov_payload)

    def _parse_moov(self, mp):
        for typ, off, size, hlen in parse_boxes_range(mp):
            if typ == b'mvhd':
                self.mvhd_payload = mp[off+hlen:off+size]
            elif typ == b'trak':
                tr = mp[off:off+size]
                h, ts = get_trak_handler_and_timescale(tr)
                self.traks.append({'trak_box': tr, 'handler': h, 'timescale': ts})
            elif typ == b'mvex':
                mvex = mp[off+hlen:off+size]
                for t2, o2, s2, h2 in parse_boxes_range(mvex):
                    if t2 == b'trex':
                        self.trexs.append(mvex[o2:o2+s2])

    def iter_fragments(self):
        off = self._iter_off
        timescale = self.traks[0]['timescale'] if self.traks else 1
        f = open(self.path, 'rb')
        try:
            while off + 8 <= self.fsize:
                f.seek(off); hdr = f.read(16)
                if len(hdr) < 8: break
                size = struct.unpack(">I", hdr[:4])[0]
                typ = hdr[4:8]; hlen = 8
                if size == 1:
                    size = struct.unpack(">Q", hdr[8:16])[0]; hlen = 16
                elif size == 0:
                    size = self.fsize - off
                if size < hlen or off + size > self.fsize: break
                if typ == b'moof':
                    moof_offset = off
                    f.seek(off); moof_bytes = f.read(size)
                    next_off = off + size
                    mdat_off = None; mdat_size = 0
                    if next_off + 8 <= self.fsize:
                        f.seek(next_off); mhdr = f.read(16)
                        msize = struct.unpack(">I", mhdr[:4])[0]
                        mtyp = mhdr[4:8]; mhlen = 8
                        if msize == 1:
                            msize = struct.unpack(">Q", mhdr[8:16])[0]; mhlen = 16
                        elif msize == 0:
                            msize = self.fsize - next_off
                        if mtyp == b'mdat':
                            mdat_off = next_off + mhlen
                            mdat_size = msize - mhlen
                            next_off = next_off + msize
                    tfdt_val = 0; tid = 1
                    for t2, o2, s2, h2 in parse_boxes_range(moof_bytes):
                        if t2 == b'traf':
                            for t3, o3, s3, h3 in parse_boxes_range(moof_bytes, o2+h2, o2+s2):
                                if t3 == b'tfhd':
                                    tid = parse_tfhd(moof_bytes[o3+h3:o3+s3])['track_id']
                                elif t3 == b'tfdt':
                                    tfdt_val = parse_tfdt(moof_bytes[o3+h3:o3+s3])
                    yield {
                        'moof_bytes': moof_bytes, 'moof_offset': moof_offset,
                        'mdat_payload_offset': mdat_off, 'mdat_payload_size': mdat_size,
                        'time_sec': tfdt_val / max(timescale, 1),
                        'track_id': tid, 'mdat_payload_bytes': None, 'path': self.path,
                    }
                    off = next_off; continue
                off += size
        finally:
            f.close()

    def copy_mdat_payload(self, frag, out_f):
        if frag.get('mdat_payload_bytes') is not None:
            out_f.write(frag['mdat_payload_bytes'])
        else:
            with open(frag['path'], 'rb') as f:
                f.seek(frag['mdat_payload_offset'])
                remaining = frag['mdat_payload_size']
                while remaining > 0:
                    chunk = f.read(min(1024*1024, remaining))
                    if not chunk: break
                    out_f.write(chunk); remaining -= len(chunk)


def scan_fmp4_duration_sec(path):
    timescale = 1; mp = None
    for b in scan_top_boxes(path):
        if b['typ'] == b'moov':
            with open(path, 'rb') as f:
                f.seek(b['payload_offset']); mp = f.read(b['payload_size'])
            break
    if mp:
        for typ, off, size, hlen in parse_boxes_range(mp):
            if typ == b'trak':
                _, ts = get_trak_handler_and_timescale(mp[off:off+size])
                timescale = ts or 1; break
    max_sec = 0.0
    with open(path, 'rb') as f:
        off = 0; fsize = os.path.getsize(path)
        while off + 8 <= fsize:
            f.seek(off); hdr = f.read(16)
            if len(hdr) < 8: break
            size = struct.unpack(">I", hdr[:4])[0]; typ = hdr[4:8]; hlen = 8
            if size == 1:
                size = struct.unpack(">Q", hdr[8:16])[0]; hlen = 16
            elif size == 0: size = fsize - off
            if size < hlen or off + size > fsize: break
            if typ == b'moof':
                f.seek(off); mb = f.read(size)
                tfdt_val = 0; dur_sum = 0
                for t2, o2, s2, h2 in parse_boxes_range(mb):
                    if t2 == b'traf':
                        tfhd = None; truns = []
                        for t3, o3, s3, h3 in parse_boxes_range(mb, o2+h2, o2+s2):
                            c = mb[o3+h3:o3+s3]
                            if t3 == b'tfhd': tfhd = parse_tfhd(c)
                            elif t3 == b'tfdt': tfdt_val = parse_tfdt(c)
                            elif t3 == b'trun': truns.append(parse_trun(c))
                        for tr in truns:
                            dur_sum += trun_duration_sum(tr, tfhd or {})
                end_sec = (tfdt_val + dur_sum) / max(timescale, 1)
                if end_sec > max_sec: max_sec = end_sec
            off += size
    return max_sec


def _patch_mvhd(payload, next_track_id=3, duration=None):
    buf = bytearray(payload)
    ver = buf[0]
    if duration is not None:
        if ver == 1:
            struct.pack_into(">Q", buf, 24, duration)
        else:
            struct.pack_into(">I", buf, 16, duration & 0xFFFFFFFF)
    struct.pack_into(">I", buf, len(buf) - 4, next_track_id)
    return bytes(buf)


def _patch_trak(trak_box, new_track_id, new_dur=None):
    buf = bytearray(trak_box)
    hdr = parse_box_header_range(buf, 0, len(buf))
    if not hdr: return trak_box
    _, _, thlen = hdr
    for typ, off, size, hlen in parse_boxes_range(buf, thlen, len(buf)):
        if typ == b'tkhd':
            p = off + hlen
            ver = buf[p]
            if ver == 1:
                id_pos = p + 20; dur_pos = p + 28; dsz = 8
            else:
                id_pos = p + 12; dur_pos = p + 20; dsz = 4
            struct.pack_into(">I", buf, id_pos, new_track_id)
            if new_dur is not None:
                if dsz == 8:
                    struct.pack_into(">Q", buf, dur_pos, new_dur)
                else:
                    struct.pack_into(">I", buf, dur_pos, new_dur & 0xFFFFFFFF)
            break
    return bytes(buf)


def mux_fmp4_sources(vsrc, asrc, out_path):
    vt = next((t for t in vsrc.traks if t['handler'] == b'vide'), None)
    at = next((t for t in asrc.traks if t['handler'] == b'soun'), None)
    if not vt or not at:
        return False
    movie_ts = struct.unpack(">I", vsrc.mvhd_payload[12:16])[0] if vsrc.mvhd_payload and vsrc.mvhd_payload[0] == 0 else 1000
    if vsrc.mvhd_payload and vsrc.mvhd_payload[0] == 1:
        movie_ts = struct.unpack(">I", vsrc.mvhd_payload[20:24])[0]
    v_dur = scan_fmp4_duration_sec(vsrc.path)
    a_dur = scan_fmp4_duration_sec(asrc.path)
    max_dur_mv = int(max(v_dur, a_dur) * movie_ts)
    new_mvhd = _patch_mvhd(vsrc.mvhd_payload, 3, max_dur_mv) if vsrc.mvhd_payload else b''
    v_trak_box = _patch_trak(vt['trak_box'], 1, int(v_dur * movie_ts))
    a_trak_box = _patch_trak(at['trak_box'], 2, int(a_dur * movie_ts))

    v_trex = None; a_trex = None
    for tr in vsrc.trexs:
        hdr = parse_box_header_range(tr, 0, len(tr))
        if hdr:
            p = hdr[2]
            tid = struct.unpack(">I", tr[p+4:p+8])[0]
            if tid == 1: v_trex = tr
    for tr in asrc.trexs:
        hdr = parse_box_header_range(tr, 0, len(tr))
        if hdr:
            p = hdr[2]
            ab = bytearray(tr)
            struct.pack_into(">I", ab, p+4, 2)
            a_trex = bytes(ab)
    if not v_trex:
        v_trex = make_box(b'trex', struct.pack(">IIIII", 0, 1, 1, 0, 0) + struct.pack(">I", 0))
    if not a_trex:
        a_trex = make_box(b'trex', struct.pack(">IIIII", 0, 2, 1, 0, 0) + struct.pack(">I", 0))
    mehd = make_box(b'mehd', struct.pack(">I", 0) + struct.pack(">I", max_dur_mv & 0xFFFFFFFF))
    mvex = make_box(b'mvex', mehd + v_trex + a_trex)
    moov = make_box(b'moov', new_mvhd + v_trak_box + a_trak_box + mvex)
    ftyp = vsrc.ftyp or make_box(b'ftyp', b'isom' + struct.pack(">I", 0x200) + b'isomiso2avc1mp41')

    try:
        with open(out_path, 'wb') as out_f:
            out_f.write(ftyp); out_f.write(moov)
            v_iter = vsrc.iter_fragments()
            a_iter = asrc.iter_fragments()
            v_frag = next(v_iter, None)
            a_frag = next(a_iter, None)
            seq = 1
            while v_frag or a_frag:
                if a_frag and (not v_frag or a_frag['time_sec'] < v_frag['time_sec']):
                    frag = a_frag; to = 2; a_frag = next(a_iter, None)
                else:
                    frag = v_frag; to = 1; v_frag = next(v_iter, None)
                new_moof = rebuild_moof(
                    frag['moof_bytes'], frag['moof_offset'],
                    frag.get('mdat_payload_offset'), to, seq
                )
                seq += 1
                out_f.write(new_moof)
                psize = frag.get('mdat_payload_size', 0)
                out_f.write(struct.pack(">I", psize + 8) + b'mdat')
                if to == 1: vsrc.copy_mdat_payload(frag, out_f)
                else: asrc.copy_mdat_payload(frag, out_f)
        return True
    except Exception as e:
        log(f"Mux error: {e}")
        return False


def _emit_audio_fragment(out_f, seq, tfdt, durs, sizes, payload):
    tfhd = make_box(b'tfhd', struct.pack(">II", 0x020000, 1))
    tfdt_b = make_box(b'tfdt', struct.pack(">I", (1 << 24)) + struct.pack(">Q", tfdt))
    trun_entries = b''.join(struct.pack(">II", d, s) for d, s in zip(durs, sizes))
    tflags = 0x000001 | 0x000100 | 0x000200
    tp = make_box(b'trun', struct.pack(">III", (0 << 24) | tflags, len(durs), 0) + trun_entries)
    traf_p = make_box(b'traf', tfhd + tfdt_b + tp)
    mfhd = make_box(b'mfhd', struct.pack(">II", 0, seq))
    moof_p = make_box(b'moof', mfhd + traf_p)
    doff = len(moof_p) + 8
    tb = make_box(b'trun', struct.pack(">III", (0 << 24) | tflags, len(durs), doff) + trun_entries)
    traf_b = make_box(b'traf', tfhd + tfdt_b + tb)
    moof_b = make_box(b'moof', mfhd + traf_b)
    out_f.write(moof_b)
    out_f.write(struct.pack(">I", len(payload) + 8) + b'mdat')
    out_f.write(payload)


def _extract_prog_audio(path):
    top = scan_top_boxes(path)
    moov = next((b for b in top if b['typ'] == b'moov'), None)
    mdat = next((b for b in top if b['typ'] == b'mdat'), None)
    if not moov or not mdat: return None
    with open(path, 'rb') as f:
        f.seek(moov['payload_offset']); mp = f.read(moov['payload_size'])
    audio_trak = None
    for typ, off, size, hlen in parse_boxes_range(mp):
        if typ == b'trak':
            tr = mp[off:off+size]
            h, _ = get_trak_handler_and_timescale(tr)
            if h == b'soun':
                audio_trak = tr; break
    if not audio_trak: return None
    mdhd_ts = get_trak_handler_and_timescale(audio_trak)[1]
    mdhd_dur = 0
    for typ, off, size, hlen in parse_boxes_range(audio_trak):
        if typ == b'mdia':
            for t2, o2, s2, h2 in parse_boxes_range(audio_trak, off + hlen, off + size):
                if t2 == b'mdhd':
                    p = o2 + h2
                    ver = audio_trak[p]
                    mdhd_dur = struct.unpack(">Q" if ver == 1 else ">I",
                                              audio_trak[p+24:p+32] if ver == 1 else audio_trak[p+16:p+20])[0]
    th = parse_box_header_range(audio_trak, 0, len(audio_trak))[2]
    stsd = smhd = dinf = hdlr = None
    stts = []; stsc = []; sizes = []; chunk_offs = []
    for typ, off, size, hlen in parse_boxes_range(audio_trak, th, len(audio_trak)):
        c = audio_trak[off+hlen:off+size]
        if typ == b'mdia':
            for t2, o2, s2, h2 in parse_boxes_range(audio_trak, off + hlen, off + size):
                if t2 == b'hdlr':
                    hdlr = audio_trak[o2:o2+s2]
        elif typ == b'minf':
            for t2, o2, s2, h2 in parse_boxes_range(audio_trak, off + hlen, off + size):
                if t2 == b'smhd': smhd = audio_trak[o2:o2+s2]
                elif t2 == b'dinf': dinf = audio_trak[o2:o2+s2]
                elif t2 == b'stbl':
                    for t3, o3, s3, h3 in parse_boxes_range(audio_trak, o2+h2, o2+s2):
                        cc = audio_trak[o3+h3:o3+s3]
                        if t3 == b'stsd': stsd = audio_trak[o3:o3+s3]
                        elif t3 == b'stts':
                            ec = struct.unpack(">I", cc[4:8])[0]; pos = 8
                            for _ in range(ec):
                                cnt, dl = struct.unpack(">II", cc[pos:pos+8]); pos += 8
                                stts.append((cnt, dl))
                        elif t3 == b'stsc':
                            ec = struct.unpack(">I", cc[4:8])[0]; pos = 8
                            for _ in range(ec):
                                fc, spc, sdi = struct.unpack(">III", cc[pos:pos+12]); pos += 12
                                stsc.append((fc, spc, sdi))
                        elif t3 == b'stsz':
                            ss, sc = struct.unpack(">II", cc[4:12]); pos = 12
                            if ss != 0: sizes = [ss] * sc
                            else:
                                for _ in range(sc):
                                    sizes.append(struct.unpack(">I", cc[pos:pos+4])[0]); pos += 4
                        elif t3 == b'stco':
                            ec = struct.unpack(">I", cc[4:8])[0]; pos = 8
                            for _ in range(ec):
                                chunk_offs.append(struct.unpack(">I", cc[pos:pos+4])[0]); pos += 4
                        elif t3 == b'co64':
                            ec = struct.unpack(">I", cc[4:8])[0]; pos = 8
                            for _ in range(ec):
                                chunk_offs.append(struct.unpack(">Q", cc[pos:pos+8])[0]); pos += 8
    durations = []
    for cnt, dl in stts:
        durations.extend([dl] * cnt)
    spc_list = []
    si = 0
    for ci in range(1, len(chunk_offs) + 1):
        while si + 1 < len(stsc) and stsc[si+1][0] <= ci: si += 1
        spc_list.append(stsc[si][1] if stsc else 0)
    return {
        'mdhd_ts': mdhd_ts, 'mdhd_dur': mdhd_dur,
        'stsd_box': stsd, 'smhd_box': smhd, 'dinf_box': dinf, 'hdlr_box': hdlr,
        'durations': durations, 'sizes': sizes,
        'chunk_offsets': chunk_offs, 'samples_per_chunk': spc_list,
    }


def progressive_audio_to_fmp4(aud_path, out_fmp4):
    parts = _extract_prog_audio(aud_path)
    if not parts: return False
    durations = parts['durations']; sizes = parts['sizes']
    mdhd_ts = parts['mdhd_ts']; mdhd_dur = parts['mdhd_dur']
    total_sec = mdhd_dur / max(mdhd_ts, 1)
    mvhd = bytearray()
    mvhd.extend(struct.pack(">I", 0))
    mvhd.extend(struct.pack(">IIII", 0, 0, 1000, int(total_sec * 1000)))
    mvhd.extend(struct.pack(">I", 0x00010000)); mvhd.extend(struct.pack(">H", 0x0100))
    mvhd.extend(b"\x00" * 10)
    mvhd.extend(struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000))
    mvhd.extend(b"\x00" * 24); mvhd.extend(struct.pack(">I", 2))
    mvhd_b = make_box(b'mvhd', bytes(mvhd))
    tkhd = bytearray()
    tkhd.extend(struct.pack(">I", 0x00000003))
    tkhd.extend(struct.pack(">IIIII", 0, 0, 1, 0, int(total_sec * 1000)))
    tkhd.extend(b"\x00" * 8); tkhd.extend(struct.pack(">HHHH", 0, 0, 0x0100, 0))
    tkhd.extend(struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000))
    tkhd.extend(struct.pack(">II", 0, 0))
    tkhd_b = make_box(b'tkhd', bytes(tkhd))
    mdhd = bytearray()
    mdhd.extend(struct.pack(">I", 0))
    mdhd.extend(struct.pack(">IIII", 0, 0, mdhd_ts, mdhd_dur))
    mdhd.extend(struct.pack(">HH", 0x55c4, 0))
    mdhd_b = make_box(b'mdhd', bytes(mdhd))
    hdlr = parts['hdlr_box'] or make_box(b'hdlr', struct.pack(">I", 0) + b'\x00'*4 + b'soun' + b'\x00'*12 + b'SoundHandler\x00')
    smhd = parts['smhd_box'] or make_box(b'smhd', struct.pack(">I", 0) + b'\x00'*4)
    dinf = parts['dinf_box'] or make_box(b'dinf', make_box(b'dref', struct.pack(">I", 0) + struct.pack(">I", 1) + make_box(b'url ', struct.pack(">I", 1))))
    stbl = make_box(b'stbl', parts['stsd_box'] +
                    make_box(b'stts', struct.pack(">II", 0, 0)) +
                    make_box(b'stsc', struct.pack(">II", 0, 0)) +
                    make_box(b'stsz', struct.pack(">III", 0, 0, 0)) +
                    make_box(b'stco', struct.pack(">II", 0, 0)))
    minf = make_box(b'minf', smhd + dinf + stbl)
    mdia = make_box(b'mdia', mdhd_b + hdlr + minf)
    trak = make_box(b'trak', tkhd_b + mdia)
    trex = make_box(b'trex', struct.pack(">IIIII", 0, 1, 1, 0, 0) + struct.pack(">I", 0))
    mvex = make_box(b'mvex', trex)
    moov = make_box(b'moov', mvhd_b + trak + mvex)
    ftyp = make_box(b'ftyp', b'isom' + struct.pack(">I", 0x200) + b'isomiso2mp41')
    try:
        with open(out_fmp4, 'wb') as out_f:
            out_f.write(ftyp); out_f.write(moov)
            seq = 1; sample_idx = 0; tfdt = 0
            with open(aud_path, 'rb') as af:
                for ci, chunk_off in enumerate(parts['chunk_offsets']):
                    spc = parts['samples_per_chunk'][ci]
                    af.seek(chunk_off)
                    chunk_total = sum(sizes[sample_idx + j] for j in range(spc))
                    chunk_data = af.read(chunk_total)
                    pos = 0
                    frag_durs = []; frag_sizes = []; frag_payload = bytearray()
                    frag_dur_total = 0
                    for _ in range(spc):
                        sz = sizes[sample_idx]
                        dur = durations[sample_idx] if sample_idx < len(durations) else 0
                        frag_durs.append(dur); frag_sizes.append(sz)
                        frag_payload.extend(chunk_data[pos:pos + sz])
                        pos += sz; frag_dur_total += dur; sample_idx += 1
                        if frag_dur_total >= mdhd_ts or len(frag_durs) >= 100:
                            _emit_audio_fragment(out_f, seq, tfdt, frag_durs, frag_sizes, frag_payload)
                            seq += 1; tfdt += frag_dur_total
                            frag_durs = []; frag_sizes = []; frag_payload = bytearray()
                            frag_dur_total = 0
                    if frag_durs:
                        _emit_audio_fragment(out_f, seq, tfdt, frag_durs, frag_sizes, frag_payload)
                        seq += 1; tfdt += frag_dur_total
        return True
    except Exception as e:
        log(f"progressive_audio_to_fmp4 error: {e}")
        return False


def mux_video_audio(vid_path, aud_path, out_path):
    v_fmp4 = has_moof(vid_path)
    a_fmp4 = has_moof(aud_path)
    if v_fmp4 and a_fmp4:
        vsrc = FMP4FileSource(vid_path)
        asrc = FMP4FileSource(aud_path)
        return mux_fmp4_sources(vsrc, asrc, out_path)
    if v_fmp4 and not a_fmp4:
        tmp_aud = out_path + ".aud.fmp4"
        try:
            if not progressive_audio_to_fmp4(aud_path, tmp_aud):
                return False
            vsrc = FMP4FileSource(vid_path)
            asrc = FMP4FileSource(tmp_aud)
            return mux_fmp4_sources(vsrc, asrc, out_path)
        finally:
            try: os.remove(tmp_aud)
            except: pass
    return False


# ═══════════════════════════════════════════════════════════════════
# Main download flow
# ═══════════════════════════════════════════════════════════════════

def download_video(url, dl_dir, progress_cb=None, log_cb=None):
    logf = log_cb or log

    if "youtube.com" in url.lower() or "youtu.be" in url.lower():
        logf("YouTube not supported in this build")
        return False

    logf("Fetching page...")
    try:
        title, video_candidates, audio_urls = fetch_urls_best(url)
    except Exception as e:
        logf(f"Page fetch failed: {e}")
        return False

    logf(f"Title: {title[:50]}")
    logf(f"Found {len(video_candidates)} videos, {len(audio_urls)} audio URLs")

    if not video_candidates:
        logf("No video candidates")
        return False

    # Probe videos
    logf("Probing candidates...")
    probed = probe_muxed_parallel(video_candidates, allow_video_only=True)
    if not probed:
        logf("No working URLs")
        return False

    probed.sort(key=lambda x: x[3]["total_size"], reverse=True)
    best_url, best_bonus, best_prog, best_res = probed[0]
    best_mb = best_res["total_size"] / 1048576
    logf(f"Best video: {best_mb:.2f} MB")

    vid = extract_video_id(url)
    out_path = os.path.join(dl_dir, f"{sanitize(title)}_{vid}.mp4")
    vid_tmp = out_path + ".video.tmp.mp4"

    logf("Downloading video...")
    if not download_with_probe(best_url, best_res, vid_tmp, progress_cb):
        logf("Video download failed")
        return False

    audio_tracks = count_audio_tracks(vid_tmp)
    logf(f"Audio tracks in video: {audio_tracks}")

    if audio_tracks > 0:
        logf("Video already has audio")
        os.replace(vid_tmp, out_path)
        return True

    logf("Video has no audio, downloading audio separately...")

    # Collect audio candidates
    audio_candidates = []
    seen = {best_url}

    # DASH audio URLs
    for sz, au, ares in probe_audio_urls(audio_urls):
        if au not in seen and sz >= 10 * 1024:
            seen.add(au)
            audio_candidates.append((sz, au, ares))

    # Progressive videos with audio
    for u, b, p, res in probed:
        if u in seen: continue
        if p and res.get("verified_audio"):
            seen.add(u)
            audio_candidates.append((res["total_size"], u, res))

    if not audio_candidates:
        logf("No audio sources found")
        os.replace(vid_tmp, out_path)
        return True

    audio_only = [c for c in audio_candidates if c[2].get("is_audio_only")]
    if audio_only:
        audio_candidates = audio_only
    audio_candidates.sort(key=lambda x: x[0], reverse=True)

    logf(f"Trying {min(3, len(audio_candidates))} audio sources...")
    for idx, (a_sz, a_url, a_res) in enumerate(audio_candidates[:3]):
        aud_tmp = out_path + ".audio.tmp.m4a"
        logf(f"Audio #{idx+1}: {a_sz/1048576:.2f} MB")
        if not download_with_probe(a_url, a_res, aud_tmp, None):
            logf("Audio download failed")
            continue
        logf("Merging...")
        if mux_video_audio(vid_tmp, aud_tmp, out_path):
            logf("Merge complete")
            try: os.remove(vid_tmp)
            except: pass
            try: os.remove(aud_tmp)
            except: pass
            return True
        else:
            logf("Merge failed, trying next")
            try: os.remove(aud_tmp)
            except: pass

    logf("All audio attempts failed, saving video-only")
    os.replace(vid_tmp, out_path)
    return True
