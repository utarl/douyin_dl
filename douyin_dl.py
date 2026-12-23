#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
抖音（Douyin）视频下载器
========================
用法:
    python douyin_dl.py <抖音链接> [选项]

支持两种链接:
    1. 短链:   https://v.douyin.com/xxxxxxx/
    2. 长链:   https://www.douyin.com/video/<视频ID>... 或分享链接

流程（与手工分析一致）:
    1) 用手机端 UA 请求链接，手动跟随重定向，记录每一跳的 URL；
       短链会先跳到 www.iesdouyin.com/share/video/<ID>/... 分享页。
    2) 抓取分享页 HTML，从内嵌数据里提取:
       - desc       视频标题（作为文件名）
       - nickname   作者
       - play_addr  视频 URI 和播放接口地址
    3) 把播放接口里的 playwm(带水印) 换成 play(无水印)，
       依次探测 1080p/720p/580p/480p 等清晰度（用 Range 请求读总大小），
       选出能拿到的最高清晰度。
    4) 流式下载保存为 "<视频标题>.mp4"。

选项:
    --outdir DIR   保存目录（默认: 当前目录）
    --ratio  XXp   强制指定清晰度（如 1080p），默认自动选最高
    --info         只提取信息不下载
    --watermark    下载带水印版本（playwm）

仅用 Python 标准库，无需安装第三方包。
"""

import argparse
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 "
             "Mobile/15E148 Safari/604.1")
REFERER = "https://www.douyin.com/"
TIMEOUT = 30
VIDEO_ID_RE = re.compile(r"(?:/video/|modalid=|aweme_id\"?\s*[:=]\s*\"?)(\d{15,25})")

RATIO_CANDIDATES = ["2160p", "1440p", "1080p", "720p", "580p", "480p", "360p"]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """不自动跟随重定向，由调用方手动逐跳跟踪。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def build_opener():
    return urllib.request.build_opener(NoRedirect)


def http_request(url, headers=None, range_header=None, opener=None, read_body=True):
    """发起 GET，返回 (status, headers, body_or_None)。是否跟随3xx取决于opener。"""
    opener = opener or build_opener()
    hdrs = {"User-Agent": MOBILE_UA, "Referer": REFERER,
            "Accept-Encoding": "identity"}
    if headers:
        hdrs.update(headers)
    if range_header:
        hdrs["Range"] = range_header
    req = urllib.request.Request(url, headers=hdrs)
    try:
        resp = opener.open(req, timeout=TIMEOUT)
        with resp:
            body = resp.read() if read_body else None
            return resp.status, dict(resp.headers), body
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), None


def follow_redirects(url, max_hops=8):
    """逐跳跟随重定向，返回 (最终URL, 经过的所有URL, 最终响应body)。"""
    hops = [url]
    opener = build_opener()
    body = None
    for _ in range(max_hops):
        status, headers, body = http_request(url, opener=opener)
        if status in (301, 302, 303, 307, 308):
            loc = headers.get("Location")
            if not loc:
                break
            url = urllib.parse.urljoin(url, loc)
            hops.append(url)
            continue
        break
    return url, hops, body


def unescape_json_str(s):
    try:
        return json.loads('"' + s + '"')
    except Exception:
        return s.replace("\\u002F", "/").replace("\\/", "/")


def find_first(pattern, text):
    m = re.search(pattern, text)
    return m.group(1) if m else None


def extract_info(body, url):
    """从分享页 HTML 提取标题/作者/播放地址。返回 dict 或 None。"""
    info = {}
    info["desc"] = unescape_json_str(find_first(r'"desc"\s*:\s*"((?:[^"\\]|\\.)*)"', body) or "")
    info["nickname"] = unescape_json_str(find_first(r'"nickname"\s*:\s*"((?:[^"\\]|\\.)*)"', body) or "")
    info["duration"] = find_first(r'"duration"\s*:\s*(\d+)', body)
    uri = find_first(r'"play_addr"\s*:\s*\{\s*"uri"\s*:\s*"([^"]+)"', body)
    if uri:
        info["video_uri"] = uri
    # play_addr 下的第一个 url_list 地址
    m = re.search(r'"play_addr".{0,400}?"url_list"\s*:\s*\[\s*"((?:[^"\\]|\\.)*)"', body, re.S)
    if m:
        info["play_url"] = unescape_json_str(m.group(1))
    vid = VIDEO_ID_RE.search(" ".join([url])) or VIDEO_ID_RE.search(body or "")
    if vid:
        info["video_id"] = vid.group(1)
    return info if info.get("play_url") else None


def to_no_watermark(url):
    return url.replace("/playwm/", "/play/")


def set_ratio(url, ratio):
    if "ratio=" in url:
        return re.sub(r"ratio=[^&]*", "ratio=" + ratio, url)
    return url + "&ratio=" + ratio


def follow_opener():
    """正常跟随重定向的 opener（探测/下载用，播放接口会302到CDN）。"""
    return urllib.request.build_opener()


def probe(url, opener=None):
    """Range 探测：返回 (可用?, 总字节数或None, 是否video类型)。不读取响应体。"""
    opener = opener or follow_opener()
    status, headers, _ = http_request(url, range_header="bytes=0-1",
                                      opener=opener, read_body=False)
    if status not in (200, 206):
        return False, None, False
    ctype = headers.get("Content-Type", "")
    is_video = "video" in ctype or "mp4" in ctype or status == 206
    total = None
    cr = headers.get("Content-Range", "")
    m = re.search(r"/(\d+)\s*$", cr)
    if m:
        total = int(m.group(1))
    elif headers.get("Content-Length"):
        try:
            total = int(headers["Content-Length"])
        except ValueError:
            pass
    return True, total, is_video


def pick_best_play_url(play_url, opener, force_ratio=None, watermark=False):
    """在候选清晰度中探测，返回 (最终URL, 清晰度, 预估大小)。"""
    base = to_no_watermark(play_url) if not watermark else play_url
    if force_ratio:
        u = set_ratio(base, force_ratio)
        ok, total, is_video = probe(u, opener)
        if ok and is_video:
            return u, force_ratio, total
        # 强制清晰度不可用时退回原始 ratio
        return base, None, None
    # 自动：探测所有不高于原始清晰度的档位，选能拿到的最高（文件最大）者
    orig_ratio = find_first(r"ratio=([^&]*)", base)
    if orig_ratio in RATIO_CANDIDATES:
        candidates = [r for r in RATIO_CANDIDATES
                      if RATIO_CANDIDATES.index(r) <= RATIO_CANDIDATES.index(orig_ratio)]
    else:
        candidates = list(RATIO_CANDIDATES)
    results = []  # (ratio, url, size)
    for ratio in candidates:
        u = set_ratio(base, ratio)
        ok, total, is_video = probe(u, opener)
        if ok and is_video and (total or 0) > 0:
            results.append((ratio, u, total))
    if not results:
        ok, total, is_video = probe(base, opener)
        if ok and is_video:
            results.append((orig_ratio or "原始", base, total))
    if results:
        best_size = max(t for _, _, t in results)
        tied = [r for r in results if r[2] == best_size]
        # 大小打平时优先页面原始档位（服务器可能忽略ratio参数，原始档位最稳）
        if orig_ratio and any(r[0] == orig_ratio for r in tied):
            pick = next(r for r in tied if r[0] == orig_ratio)
        else:
            pick = tied[0]
        return pick[1], pick[0], pick[2]
    return base, None, None


def safe_filename(name, suffix=".mp4"):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip().strip(". ")
    name = re.sub(r"\s+", " ", name)
    if not name:
        name = "douyin_video"
    return name[:100] + suffix


READ_TIMEOUT = 60  # 单次socket读超时（秒）
MAX_ATTEMPTS = 300  # 断线重连最大次数（超长视频CDN会频繁掐断连接）


def download(url, out_path, opener, expected=None):
    """支持断点续传的流式下载。

    超长视频的CDN会在传输中途掐断连接（单次连接约十几~几十MB），
    这里捕获断流后用 Range 头从已下载位置继续，直到文件完整。
    """
    attempt = 0
    total = expected
    while True:
        attempt += 1
        pos = os.path.getsize(out_path) if os.path.exists(out_path) else 0
        # 已经下载完整则直接结束
        if total and pos >= total:
            print(f"\r  完成 {pos/1e6:.1f} MB / {total/1e6:.1f} MB (100%)      ")
            return pos
        headers = {"User-Agent": MOBILE_UA, "Referer": REFERER,
                   "Accept-Encoding": "identity"}
        if pos:
            headers["Range"] = f"bytes={pos}-"
        req = urllib.request.Request(url, headers=headers)
        try:
            resp = opener.open(req, timeout=READ_TIMEOUT)
        except urllib.error.HTTPError as e:
            if e.code in (403, 404, 410, 416):
                raise RuntimeError(f"服务器拒绝下载 (HTTP {e.code})") from e
            if attempt >= MAX_ATTEMPTS:
                raise
            time.sleep(min(2 ** min(attempt, 4), 30))
            continue
        except OSError:
            if attempt >= MAX_ATTEMPTS:
                raise
            time.sleep(min(2 ** min(attempt, 4), 30))
            continue
        with resp:
            status = getattr(resp, "status", 200)
            # 服务器忽略Range返回200时，截断文件从头再来
            if pos and status == 200:
                pos = 0
                with open(out_path, "r+b") as f0:
                    f0.truncate(0)
            # 确定总大小
            cr = resp.headers.get("Content-Range", "")
            m = re.search(r"/(\d+)\s*$", cr)
            if m:
                total = int(m.group(1))
            elif resp.headers.get("Content-Length"):
                total = pos + int(resp.headers["Content-Length"])
            mode = "ab" if pos else "wb"
            with open(out_path, mode) as f:
                chunk = 1024 * 256
                last_print = 0.0
                try:
                    while True:
                        data = resp.read(chunk)
                        if not data:
                            break
                        f.write(data)
                        pos += len(data)
                        now = time.time()
                        if now - last_print > 3 and total:
                            print(f"\r  下载中 {pos/1e6:.1f} MB / {total/1e6:.1f} MB "
                                  f"({pos*100//total}%)", end="", flush=True)
                            last_print = now
                except (OSError, http.client.HTTPException):
                    pass  # 中途断流，外层循环续传
        # 完整性判断
        if total is None:
            print(f"\r  完成 {pos/1e6:.1f} MB           ")
            return pos
        if pos >= total:
            print(f"\r  完成 {pos/1e6:.1f} MB / {total/1e6:.1f} MB (100%)      ")
            return pos
        if attempt >= MAX_ATTEMPTS:
            raise RuntimeError(
                f"下载不完整: {pos/1e6:.1f}/{total/1e6:.1f} MB，"
                f"已重试 {attempt} 次仍被服务器掐断")
        time.sleep(1)


SHARE_TEXT_URL_RE = re.compile(
    r"""https?://[^\s"'<>，。！？；]+(?:v\.douyin\.com|iesdouyin\.com|douyin\.com)/[^\s"'<>，。！？；]+""")


def extract_link(text):
    """从任意文本（如抖音分享口令整段话）中提取第一个抖音链接。"""
    urls = SHARE_TEXT_URL_RE.findall(text)
    # 优先短链 v.douyin.com
    short = [u for u in urls if "v.douyin.com" in u]
    return (short or urls or [None])[0]


def main():
    ap = argparse.ArgumentParser(description="抖音无水印视频下载器（自动选最高清晰度）")
    ap.add_argument("url", help="抖音链接，或包含链接的整段分享文字")
    ap.add_argument("--outdir", default=".", help="保存目录（默认当前目录）")
    ap.add_argument("--ratio", help="强制清晰度，如 1080p")
    ap.add_argument("--info", action="store_true", help="只提取信息，不下载")
    ap.add_argument("--watermark", action="store_true", help="保留水印版本")
    args = ap.parse_args()

    # 参数可能是纯链接，也可能是整段分享文字 -> 统一先提取链接
    raw = args.url.strip()
    url = extract_link(raw)
    if url is None:
        # 没找到完整URL，试试裸短链形式（如 v.douyin.com/xxxx）
        url = extract_link("https://" + raw) if re.match(r"^[\w.-]+\.[a-z]+/\S+$", raw, re.I) else None
    if url is None:
        print("错误: 未能从输入中提取到抖音链接。", file=sys.stderr)
        sys.exit(1)
    if url != raw:
        print(f"提取到链接: {url}")

    print(f"[1/4] 跟随重定向: {url}")
    final_url, hops, body = follow_redirects(url)
    for h in hops[1:]:
        print(f"      -> {h[:120]}")

    # 若最终不是分享页但拿到了视频ID，主动构造 iesdouyin 分享页
    vid_match = VIDEO_ID_RE.search(final_url) or VIDEO_ID_RE.search(body.decode("utf-8", "ignore") if body else "")
    info = None
    if body and b"play_addr" in body:
        text = body.decode("utf-8", "ignore")
        info = extract_info(text, final_url)
    if info is None and vid_match:
        vid = vid_match.group(1)
        share = f"https://www.iesdouyin.com/share/video/{vid}/?region=CN"
        print(f"      从分享页补取信息: {share}")
        _, _, body2 = http_request(share)
        if body2:
            info = extract_info(body2.decode("utf-8", "ignore"), share)

    if info is None:
        print("错误: 无法从页面中提取视频信息（链接失效或被反爬拦截）。", file=sys.stderr)
        sys.exit(1)

    print(f"[2/4] 视频信息:")
    print(f"      标题:   {info['desc'] or '(未提取到)'}")
    print(f"      作者:   {info.get('nickname') or '(未提取到)'}")
    print(f"      视频ID: {info.get('video_uri') or info.get('video_id') or '?'}")
    dur = info.get("duration")
    if dur:
        d = int(dur)
        if d > 86400:  # 部分页面duration以毫秒上报（如超长视频）
            d //= 1000
        print(f"      时长:   {d//60}分{d%60}秒")

    if args.info:
        print(f"      播放地址: {info['play_url']}")
        return

    opener = follow_opener()  # 探测和下载需要跟随302到CDN
    print(f"[3/4] 探测最高可用清晰度{'（指定 ' + args.ratio + '）' if args.ratio else ''} ...")
    play_url, ratio, size = pick_best_play_url(info["play_url"], opener,
                                               force_ratio=args.ratio,
                                               watermark=args.watermark)
    print(f"      选用: {ratio or '原始'}  预估大小: {(size or 0)/1e6:.1f} MB")
    print(f"      地址: {play_url[:150]}")

    os.makedirs(args.outdir, exist_ok=True)
    name = safe_filename(info["desc"] or "douyin_video")
    out_path = os.path.join(args.outdir, name)
    if os.path.exists(out_path):
        out_path = os.path.join(args.outdir,
                                safe_filename(info["desc"] or "douyin_video")
                                .replace(".mp4", f"-{int(time.time())}.mp4"))

    print(f"[4/4] 下载到: {out_path}")
    n = download(play_url, out_path, opener, expected=size)
    print(f"完成: {out_path}  ({n/1e6:.1f} MB)")


if __name__ == "__main__":
    main()