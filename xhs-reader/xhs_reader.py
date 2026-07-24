"""
小红书阅读器 — 让 Claude 能"看"小红书
丢一个链接进来，解析出文字、图片、视频帧，给 Claude Code 阅读。
"""

import re
import json
import sys
import os
import urllib.request
import urllib.error
import tempfile
import subprocess
from pathlib import Path

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/17.0 Mobile/15E148 Safari/604.1"
)

OUTPUT_DIR = Path(tempfile.gettempdir()) / "clark_xhs"


def fetch_page(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": MOBILE_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    with urllib.request.urlopen(req, timeout=15) as resp:
        final_url = resp.url
        html = resp.read().decode("utf-8", errors="replace")
    return final_url, html


def resolve_short_link(url):
    if "xhslink.com" in url:
        req = urllib.request.Request(url, headers={"User-Agent": MOBILE_UA})
        req.method = "HEAD"
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.url
        except urllib.error.HTTPError as e:
            if e.headers.get("Location"):
                return e.headers["Location"]
    return url


def extract_initial_state(html):
    pattern = r'window\.__INITIAL_STATE__\s*=\s*(\{.+?\})\s*(?:</script>|;)'
    m = re.search(pattern, html, re.DOTALL)
    if not m:
        return None
    raw = m.group(1)
    raw = raw.replace("undefined", "null")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raw_clean = re.sub(r',\s*}', '}', raw)
        raw_clean = re.sub(r',\s*]', ']', raw_clean)
        return json.loads(raw_clean)


def get_note_data(state):
    candidates = [
        lambda s: s["noteData"]["data"]["noteData"],
        lambda s: s["note"]["noteDetailMap"][list(s["note"]["noteDetailMap"].keys())[0]]["note"],
        lambda s: list(s["note"]["noteDetailMap"].values())[0]["note"],
    ]
    for fn in candidates:
        try:
            result = fn(state)
            if result:
                return result
        except (KeyError, IndexError, TypeError):
            continue
    return None


def download_image(url, filepath):
    req = urllib.request.Request(url, headers={"User-Agent": MOBILE_UA})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            with open(filepath, "wb") as f:
                f.write(resp.read())
        return True
    except Exception:
        return False


def get_best_image_url(img_item):
    if "infoList" in img_item:
        for info in img_item["infoList"]:
            if info.get("imageScene") == "WB_DFT":
                return info.get("url")
        if img_item["infoList"]:
            return img_item["infoList"][-1].get("url")
    for key in ["urlDefault", "url"]:
        if key in img_item and img_item[key]:
            return img_item[key]
    return None


def get_video_url(note):
    candidates = [
        lambda n: n["video"]["media"]["stream"]["h264"][0]["masterUrl"],
        lambda n: n["video"]["media"]["stream"]["h264"][0]["backupUrls"][0],
        lambda n: "https://sns-video-bd.xhscdn.com/" + n["video"]["consumer"]["originVideoKey"],
        lambda n: n["video"]["url"],
    ]
    for fn in candidates:
        try:
            url = fn(note)
            if url:
                return url
        except (KeyError, IndexError, TypeError):
            continue
    return None


def download_video(url, filepath, max_mb=200):
    req = urllib.request.Request(url, headers={"User-Agent": MOBILE_UA})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read(max_mb * 1024 * 1024)
            with open(filepath, "wb") as f:
                f.write(data)
        return True
    except Exception:
        return False


def extract_frames(video_path, output_dir):
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(video_path)],
            capture_output=True, text=True, timeout=30
        )
        duration = float(result.stdout.strip())
    except Exception:
        duration = 60

    num_frames = max(4, min(8, int(duration / 8)))
    fps_val = num_frames / duration

    frame_pattern = str(output_dir / "frame-%02d.jpg")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(video_path),
         "-vf", f"fps={fps_val},scale='min(960,iw)':-2",
         "-q:v", "4", frame_pattern],
        capture_output=True, timeout=120
    )

    frames = sorted(output_dir.glob("frame-*.jpg"))
    return frames


def read_note(url):
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    print(f"[1/5] 解析链接...")
    url = resolve_short_link(url)

    print(f"[2/5] 抓取页面...")
    final_url, html = fetch_page(url)

    print(f"[3/5] 提取数据...")
    state = extract_initial_state(html)
    if not state:
        print("ERROR: 找不到 __INITIAL_STATE__，可能需要登录或链接无效")
        return None

    note = get_note_data(state)
    if not note:
        print("ERROR: 无法提取笔记数据")
        return None

    title = note.get("title", "")
    desc = note.get("desc", "")
    author = note.get("user", {}).get("nickname", "未知")
    interact = note.get("interactInfo", {})
    likes = interact.get("likedCount", "?")
    collects = interact.get("collectedCount", "?")
    comments = interact.get("commentCount", "?")
    note_type = note.get("type", "")

    print(f"\n{'='*50}")
    print(f"作者: {author}")
    print(f"标题: {title}")
    print(f"正文: {desc[:500]}{'...' if len(desc) > 500 else ''}")
    print(f"互动: {likes}赞 | {collects}收藏 | {comments}评论")
    print(f"类型: {'视频' if note_type == 'video' else '图文'}")
    print(f"{'='*50}\n")

    image_paths = []
    image_list = note.get("imageList", [])
    if image_list:
        print(f"[4/5] 下载配图 ({len(image_list)} 张)...")
        for i, img in enumerate(image_list):
            img_url = get_best_image_url(img)
            if img_url:
                if not img_url.startswith("http"):
                    img_url = "https:" + img_url
                filepath = OUTPUT_DIR / f"img_{i+1}.jpg"
                if download_image(img_url, filepath):
                    image_paths.append(str(filepath))
                    print(f"  图{i+1}: {filepath}")
    else:
        print("[4/5] 无配图")

    frame_paths = []
    if note_type == "video":
        video_url = get_video_url(note)
        if video_url:
            print(f"[5/5] 下载视频并抽帧...")
            video_path = OUTPUT_DIR / "video.mp4"
            if download_video(video_url, video_path):
                frames_dir = OUTPUT_DIR / "frames"
                frames_dir.mkdir(exist_ok=True)
                frames = extract_frames(video_path, frames_dir)
                frame_paths = [str(f) for f in frames]
                print(f"  抽取 {len(frames)} 帧: {frames_dir}")
                video_path.unlink(missing_ok=True)
            else:
                print("  视频下载失败，降级为封面+文字")
        else:
            print("[5/5] 未找到视频直链")
    else:
        print("[5/5] 非视频笔记，跳过")

    return {
        "title": title,
        "desc": desc,
        "author": author,
        "likes": likes,
        "collects": collects,
        "comments": comments,
        "type": note_type,
        "images": image_paths,
        "frames": frame_paths,
        "url": final_url,
    }


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("用法: python xhs_reader.py <小红书链接>")
        sys.exit(1)
    read_note(sys.argv[1])
