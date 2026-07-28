# -*- coding: utf-8 -*-
"""B站提取小助手 —— 本地小网页,贴链接提取B站视频/音频。

零第三方依赖:HTTP 全走 curl 子进程(python 自己的网络栈 TLS 指纹会被
B站 API 412 拦下,curl 不会 —— 2026-07-23 实测),音频转码走 ffmpeg。
双击「双击启动.bat」使用。
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
APP_NAME = "B站提取小助手"
APP_VERSION = "2.0.0"
PORT = 8766
DEFAULT_DOWNLOAD_DIR = os.path.join(os.path.expanduser("~"), "Downloads", "B站提取")
DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA", BASE_DIR), APP_NAME)
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
SESSDATA_FILE = os.path.join(DATA_DIR, "sessdata.txt")
LEGACY_SESSDATA_FILE = os.path.join(BASE_DIR, "sessdata.txt")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

# ── 当前任务 + 单工人后台队列 ──────────────────────────────────────
TASK = {
    "state": "idle",
    "progress": 0,
    "detail": "等你贴 B 站视频链接",
    "version": APP_VERSION,
}
TASK_LOCK = threading.Lock()
QUEUE_LOCK = threading.RLock()
PENDING = []
HISTORY = []
ACTIVE_JOB = None
WORKER_ACTIVE = False
CONTROL = {"pause": False, "process": None}
INSTANCE_MUTEX_HANDLE = None


def load_settings():
    data = {}
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as handle:
            loaded = json.load(handle)
            if isinstance(loaded, dict):
                data = loaded
    except (OSError, ValueError, TypeError):
        pass
    download_dir = data.get("download_dir")
    gravity_dir = data.get("gravity_dir")
    return {
        "download_dir": (
            os.path.normpath(download_dir)
            if download_dir and os.path.isabs(download_dir)
            else DEFAULT_DOWNLOAD_DIR
        ),
        "gravity_dir": (
            os.path.normpath(gravity_dir)
            if gravity_dir and os.path.isabs(gravity_dir)
            else ""
        ),
    }


SETTINGS = load_settings()
DOWNLOAD_DIR = SETTINGS["download_dir"]
GRAVITY_FOCUS_DIR = SETTINGS["gravity_dir"]


def save_settings(download_dir=None, gravity_dir=None):
    global DOWNLOAD_DIR, GRAVITY_FOCUS_DIR
    if download_dir is not None:
        DOWNLOAD_DIR = os.path.normpath(os.path.abspath(download_dir))
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    if gravity_dir is not None:
        GRAVITY_FOCUS_DIR = (
            os.path.normpath(os.path.abspath(gravity_dir)) if gravity_dir else ""
        )
    os.makedirs(DATA_DIR, exist_ok=True)
    temp = SETTINGS_FILE + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(
            {"download_dir": DOWNLOAD_DIR, "gravity_dir": GRAVITY_FOCUS_DIR},
            handle,
            ensure_ascii=False,
            indent=2,
        )
    os.replace(temp, SETTINGS_FILE)


def choose_folder(initial, description):
    if os.name != "nt":
        return ""
    script = (
        "Add-Type -AssemblyName System.Windows.Forms;"
        "$d=New-Object System.Windows.Forms.FolderBrowserDialog;"
        "$d.Description=[Environment]::GetEnvironmentVariable('B_HELPER_FOLDER_DESC');"
        "$d.ShowNewFolderButton=$true;"
        "$d.SelectedPath=[Environment]::GetEnvironmentVariable('B_HELPER_INITIAL_DIR');"
        "if($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK)"
        "{[Console]::OutputEncoding=[Text.Encoding]::UTF8;Write-Output $d.SelectedPath}"
    )
    env = os.environ.copy()
    env["B_HELPER_INITIAL_DIR"] = initial or DEFAULT_DOWNLOAD_DIR
    env["B_HELPER_FOLDER_DESC"] = description
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-STA", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        env=env,
        creationflags=flags,
    )
    return result.stdout.strip()


def acquire_instance_mutex():
    global INSTANCE_MUTEX_HANDLE
    if os.name != "nt":
        return True
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    handle = kernel32.CreateMutexW(None, False, "Local\\BilibiliVideoHelper8766")
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == 183:
        kernel32.CloseHandle(handle)
        return False
    INSTANCE_MUTEX_HANDLE = handle
    return True


def set_task(**kw):
    with TASK_LOCK:
        TASK.update(kw)


def find_ffmpeg():
    bundle = getattr(sys, "_MEIPASS", "")
    for candidate in (
        os.path.join(bundle, "bin", "ffmpeg.exe"),
        os.path.join(bundle, "ffmpeg.exe"),
        os.path.join(BASE_DIR, "bin", "ffmpeg.exe"),
    ):
        if candidate and os.path.isfile(candidate):
            return candidate
    p = shutil.which("ffmpeg")
    if p:
        return p
    root = os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages")
    if os.path.isdir(root):
        for name in os.listdir(root):
            if name.lower().startswith("gyan.ffmpeg"):
                pkg = os.path.join(root, name)
                for sub in os.listdir(pkg):
                    cand = os.path.join(pkg, sub, "bin", "ffmpeg.exe")
                    if os.path.isfile(cand):
                        return cand
    return None


FFMPEG = find_ffmpeg()


def read_sessdata():
    for path in (SESSDATA_FILE, LEGACY_SESSDATA_FILE):
        try:
            with open(path, encoding="utf-8") as f:
                value = f.read().strip()
            if value:
                return value
        except OSError:
            pass
    return ""


def cookie_header():
    parts = []
    sd = read_sessdata()
    if sd:
        parts.append("SESSDATA=" + sd)
    buvid = getattr(cookie_header, "_buvid", None)
    if buvid is None:
        buvid = ""
        try:
            raw = curl_text("https://api.bilibili.com/x/frontend/finger/spi")
            d = json.loads(raw)
            buvid = "buvid3=%s; buvid4=%s" % (d["data"]["b_3"], d["data"]["b_4"])
        except Exception:
            pass
        cookie_header._buvid = buvid
    if buvid:
        parts.append(buvid)
    return "; ".join(parts)


def curl_text(url, referer="https://www.bilibili.com/", cookies=""):
    """API 请求:curl 拿文本。B站 API 会 412 掉 python 网络栈,必须用 curl。"""
    cmd = ["curl", "-s", "--max-time", "30", "-A", UA, "-H", "Referer: " + referer]
    if cookies:
        cmd += ["-H", "Cookie: " + cookies]
    cmd.append(url)
    out = subprocess.run(cmd, capture_output=True, timeout=40)
    return out.stdout.decode("utf-8", "replace")


def api(url):
    raw = curl_text(url, cookies=cookie_header())
    d = json.loads(raw)
    if d.get("code") != 0:
        raise RuntimeError("B站接口拒绝: %s %s" % (d.get("code"), d.get("message", "")))
    return d["data"]


def parse_bvid(text):
    m = re.search(r"BV[0-9A-Za-z]{10}", text or "")
    if m:
        return m.group(0)
    # b23.tv 短链:请求一次拿跳转目标
    m = re.search(r"https?://b23\.tv/\S+", text or "")
    if m:
        out = subprocess.run(
            ["curl", "-s", "-o", os.devnull, "-w", "%{redirect_url}", "-A", UA, m.group(0)],
            capture_output=True, timeout=30)
        m2 = re.search(r"BV[0-9A-Za-z]{10}", out.stdout.decode("utf-8", "replace"))
        if m2:
            return m2.group(0)
    return None


def extract_inputs(text):
    """从多行文字提取 B 站视频地址/BV 号，保持顺序并去重。"""
    found = []
    seen = set()
    token_pattern = re.compile(
        r"https?://(?:www\.)?bilibili\.com/video/BV[0-9A-Za-z]{10}[^\s]*"
        r"|https?://b23\.tv/[0-9A-Za-z]+[^\s]*"
        r"|BV[0-9A-Za-z]{10}",
        re.IGNORECASE,
    )
    for match in token_pattern.finditer(text or ""):
        token = match.group(0).rstrip(".,，。；;）)]}>\"'")
        bvid = re.search(r"BV[0-9A-Za-z]{10}", token, re.IGNORECASE)
        if bvid:
            value = "https://www.bilibili.com/video/" + bvid.group(0)
            key = bvid.group(0).lower()
        else:
            parsed = urllib.parse.urlsplit(token)
            value = urllib.parse.urlunsplit(
                ("https", parsed.netloc.lower(), parsed.path.rstrip("/"), "", "")
            )
            key = value.lower()
        if key not in seen:
            found.append(value)
            seen.add(key)
    return found


def clean_name(title):
    s = re.sub(r'[\\/:*?"<>|\r\n]', "", title or "").strip()
    s = re.sub(r"\s+", " ", s)
    return s[:50] or "未命名"


def human_mb(n):
    return round(n / 1048576)


def curl_download(url, dest, expect_size, referer="https://www.bilibili.com/"):
    """断点续传下载:大文件被 CDN 掐断是常态,循环 -C - 续到齐为止。
    支持暂停:CONTROL['pause']=True 时杀掉 curl 原地等,恢复后从断点续。"""
    if expect_size and os.path.isfile(dest) and os.path.getsize(dest) >= expect_size:
        return True
    for _ in range(60):
        if CONTROL["pause"]:
            set_task(paused=True)
            while CONTROL["pause"]:
                time.sleep(0.5)
            set_task(paused=False)
        cmd = ["curl", "-s", "-C", "-", "--retry", "5", "--retry-all-errors",
               "-A", UA, "-H", "Referer: " + referer, "-o", dest, url]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        CONTROL["process"] = proc
        while proc.poll() is None:
            if CONTROL["pause"]:
                proc.kill()
                break
            time.sleep(0.5)
        CONTROL["process"] = None
        size = os.path.getsize(dest) if os.path.exists(dest) else 0
        if expect_size and size >= expect_size:
            return True
        if proc.returncode == 0 and not expect_size:
            return True
        time.sleep(1)
    return False


def watch_progress(dest, expect_size, label):
    """后台线程盯文件大小刷进度。"""
    def run():
        while True:
            with TASK_LOCK:
                if TASK.get("state") != "working" or TASK.get("_watch") != dest:
                    return
                paused = TASK.get("paused")
            size = os.path.getsize(dest) if os.path.exists(dest) else 0
            pct = min(99, int(size * 100 / expect_size)) if expect_size else 0
            word = "已暂停" if paused else label
            set_task(progress=pct, detail="%s %d / %d MB" % (word, human_mb(size), human_mb(expect_size)))
            time.sleep(1)
    threading.Thread(target=run, daemon=True).start()


def do_extract(
    link,
    mode,
    to_gravity,
    job_id=None,
    download_dir=None,
    gravity_dir=None,
):
    try:
        target_dir = os.path.normpath(download_dir or DOWNLOAD_DIR)
        target_gravity = os.path.normpath(gravity_dir) if gravity_dir else ""
        os.makedirs(target_dir, exist_ok=True)
        CONTROL["pause"] = False
        set_task(state="working", progress=0, detail="解析链接…", title="", file="",
                 quality="", paused=False, version=APP_VERSION, job_id=job_id,
                 mode=mode, download_dir=target_dir)
        bvid = parse_bvid(link)
        if not bvid:
            raise RuntimeError("没认出 BV 号,检查一下链接")
        view = api("https://api.bilibili.com/x/web-interface/view?bvid=" + bvid)
        title = clean_name(view["title"])
        cid = view["cid"]
        referer = "https://www.bilibili.com/video/%s/" % bvid
        set_task(title=title, detail="拿清晰度列表…")

        if mode == "video":
            # H5 外链接口:单 mp4 直链,免合并;登录(SESSDATA)时可到 1080P
            data = api("https://api.bilibili.com/x/player/playurl?bvid=%s&cid=%s"
                       "&platform=html5&high_quality=1&qn=80" % (bvid, cid))
            durl = data["durl"][0]
            qmap = {127: "8K", 120: "4K", 116: "1080P60", 112: "1080P+", 80: "1080P",
                    64: "720P", 32: "480P", 16: "360P"}
            q = qmap.get(data.get("quality"), str(data.get("quality")))
            dest = os.path.join(target_dir, "%s_%s.mp4" % (title, q))
            set_task(_watch=dest, quality=q,
                     detail="开始下载 %s(%d MB)…" % (q, human_mb(durl["size"])))
            watch_progress(dest, durl["size"], "视频下载中")
            if not curl_download(durl["url"], dest, durl["size"], referer):
                raise RuntimeError("下载反复被掐断,稍后再试")
            final = dest
        else:
            # 音频:DASH 接口的独立音轨,不登录也能拿最高码率
            data = api("https://api.bilibili.com/x/player/playurl?bvid=%s&cid=%s"
                       "&fnval=16" % (bvid, cid))
            audios = (data.get("dash") or {}).get("audio") or []
            if not audios:
                raise RuntimeError("这个视频没有独立音轨")
            best = max(audios, key=lambda a: a.get("bandwidth", 0))
            set_task(quality="%d kbps" % round(best.get("bandwidth", 0) / 1000))
            tmp = os.path.join(target_dir, "_%s_audio.m4s" % bvid)
            est = 0
            try:
                probe = subprocess.run(
                    ["curl", "-s", "-I", "-A", UA, "-H", "Referer: " + referer, best["baseUrl"]],
                    capture_output=True, timeout=30).stdout.decode("utf-8", "replace")
                m = re.search(r"[Cc]ontent-[Ll]ength:\s*(\d+)", probe)
                est = int(m.group(1)) if m else 0
            except Exception:
                pass
            set_task(_watch=tmp, detail="下载音轨…")
            watch_progress(tmp, est, "音频下载中")
            if not curl_download(best["baseUrl"], tmp, est, referer):
                raise RuntimeError("音轨下载失败,稍后再试")
            if not FFMPEG:
                raise RuntimeError("没找到 ffmpeg,转码不了(winget install Gyan.FFmpeg)")
            set_task(_watch="", detail="转码中…", progress=99)
            if mode == "mp3":
                final = os.path.join(target_dir, title + ".mp3")
                subprocess.run([FFMPEG, "-y", "-i", tmp, "-b:a", "192k", final],
                               capture_output=True, timeout=1800)
            else:
                final = os.path.join(target_dir, title + ".m4a")
                subprocess.run([FFMPEG, "-y", "-i", tmp, "-c:a", "copy", final],
                               capture_output=True, timeout=600)
            try:
                os.remove(tmp)
            except OSError:
                pass
            if not os.path.exists(final) or os.path.getsize(final) < 1024:
                raise RuntimeError("转码失败")

        note = ""
        if to_gravity:
            # 按 Gravity 专注媒体库命名规矩灌入:media_<毫秒ts>_<名>.<后缀>
            if target_gravity and os.path.isdir(target_gravity):
                ext = os.path.splitext(final)[1]
                dst = os.path.join(target_gravity,
                                   "media_%d_%s%s" % (int(time.time() * 1000), title, ext))
                shutil.copy2(final, dst)
                note = "已灌进 Gravity 专注媒体库"
            else:
                note = "没找到 Gravity 媒体库目录,只留在下载文件夹"
        set_task(state="done", progress=100, file=os.path.basename(final), paused=False,
                 detail="完成！文件已保存到：%s%s" % (
                     target_dir,
                     ("；" + note) if note else "",
                 ))
    except Exception as e:
        set_task(state="error", detail=str(e))
    finally:
        CONTROL["process"] = None


def job_public(job):
    return {
        "id": job["id"],
        "link": job["link"],
        "mode": job["mode"],
        "download_dir": job["download_dir"],
        "gravity": job["gravity"],
        "gravity_dir": job["gravity_dir"],
        "created": job["created"],
    }


def queue_snapshot():
    with TASK_LOCK:
        task = {key: value for key, value in TASK.items() if not key.startswith("_")}
    with QUEUE_LOCK:
        task.update({
            "worker_active": WORKER_ACTIVE,
            "queue_count": len(PENDING),
            "pending": [job_public(job) for job in PENDING[:20]],
            "current_job": job_public(ACTIVE_JOB) if ACTIVE_JOB else None,
            "history": list(HISTORY[:10]),
        })
    return task


def queue_worker():
    global ACTIVE_JOB, WORKER_ACTIVE
    while True:
        with QUEUE_LOCK:
            if not PENDING:
                ACTIVE_JOB = None
                WORKER_ACTIVE = False
                return
            job = PENDING.pop(0)
            ACTIVE_JOB = job
        do_extract(
            job["link"],
            job["mode"],
            job["gravity"],
            job["id"],
            job["download_dir"],
            job["gravity_dir"],
        )
        with TASK_LOCK:
            result = {
                "id": job["id"],
                "link": job["link"],
                "mode": job["mode"],
                "download_dir": job["download_dir"],
                "state": TASK.get("state", "error"),
                "title": TASK.get("title", ""),
                "detail": TASK.get("detail", ""),
                "file": TASK.get("file", ""),
                "finished": time.time(),
            }
        with QUEUE_LOCK:
            HISTORY.insert(0, result)
            del HISTORY[20:]
            ACTIVE_JOB = None


def enqueue(text, mode, to_gravity=False):
    global WORKER_ACTIVE
    if mode not in ("video", "m4a", "mp3"):
        raise ValueError("不认识这个提取模式")
    links = extract_inputs(text)
    if not links:
        raise ValueError("没认出 B 站视频链接。可以每行贴一个 BV、bilibili.com 或 b23.tv 地址。")
    start_worker = False
    now = time.time()
    with QUEUE_LOCK:
        existing = {job["link"].lower() for job in PENDING}
        if ACTIVE_JOB:
            existing.add(ACTIVE_JOB["link"].lower())
        ahead = len(PENDING) + (1 if ACTIVE_JOB else 0)
        added = []
        duplicates = 0
        for index, link in enumerate(links):
            if link.lower() in existing:
                duplicates += 1
                continue
            job = {
                "id": "%d-%d" % (time.time_ns(), index),
                "link": link,
                "mode": mode,
                # 与 X 助手一致：入队时锁定文件夹，后来切换只影响新任务。
                "download_dir": DOWNLOAD_DIR,
                "gravity": bool(to_gravity),
                "gravity_dir": GRAVITY_FOCUS_DIR,
                "created": now,
            }
            PENDING.append(job)
            added.append(job)
            existing.add(link.lower())
        if added and not WORKER_ACTIVE:
            WORKER_ACTIVE = True
            start_worker = True
        waiting = len(PENDING)
    if start_worker:
        threading.Thread(
            target=queue_worker,
            name="bilibili-helper-queue",
            daemon=True,
        ).start()
    return {
        "ok": True,
        "added": len(added),
        "duplicates": duplicates,
        "ahead": ahead,
        "queue_count": waiting,
        "msg": (
            "已加入 %d 条，前面还有 %d 条" % (len(added), ahead)
            if added
            else "这些链接已经在当前任务或等待队列里"
        ),
    }


PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light">
<link rel="icon" href="data:,">
<title>B站提取小助手</title>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: "Microsoft YaHei UI", system-ui, sans-serif; background: #f5f5f7;
  color: #1d1d1f; -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale;
  text-rendering: optimizeLegibility; display: flex; justify-content: center; padding: 48px 16px; }
.card { background: #fff; border-radius: 20px; padding: 32px 28px; width: 100%;
  max-width: 520px; box-shadow: 0 8px 32px rgba(0,0,0,.07); }
h1 { font-size: 22px; margin-bottom: 4px; }
.sub { color: #86868b; font-size: 13px; margin-bottom: 24px; }
textarea { width: 100%; height: 72px; border: 1.5px solid #e5e5ea; border-radius: 12px;
  padding: 12px; font-size: 14px; resize: none; outline: none; font-family: inherit; }
textarea:focus { border-color: #c43e69; }
.modes { display: flex; gap: 8px; margin: 16px 0; }
.mode { flex: 1; border: 1.5px solid #e5e5ea; border-radius: 12px; padding: 10px 4px;
  text-align: center; font-size: 13px; cursor: pointer; user-select: none; transition: all .15s; }
.mode.on { border-color: #c43e69; background: #fff1f5; color: #b8325c; font-weight: 600; }
.opt { display: flex; align-items: center; gap: 8px; font-size: 13px; color: #515154;
  margin-bottom: 20px; cursor: pointer; user-select: none; }
.opt input { accent-color: #c43e69; width: 18px; height: 18px; }
button.go { width: 100%; min-height:48px; margin-top:20px; background: #c43e69; color: #fff; border: 0; border-radius: 12px;
  padding: 14px; font-size: 15px; font-weight: 600; cursor: pointer; }
button.go:disabled { background: #e7a9bc; cursor: default; }
.stat { margin-top: 20px; font-size: 13px; color: #515154; min-height: 20px; line-height: 1.6;
  word-break: break-all; }
.bar { height: 6px; background: #eee; border-radius: 3px; margin-top: 10px; overflow: hidden;
  display: none; }
.bar i { display: block; height: 100%; width: 0; background: #c43e69; border-radius: 3px;
  transition: width .5s; }
.done { color: #34a853; font-weight: 600; }
.err { color: #d93025; font-weight: 600; }
.qb { display: none; background: #fff1f5; color: #b8325c; font-size: 12px; font-weight: 700;
  border-radius: 6px; padding: 2px 8px; margin-right: 6px; vertical-align: middle; }
button.pause { width: 100%; min-height:44px; margin-top: 10px; background: #fff; color: #b8325c;
  border: 1.5px solid #c43e69; border-radius: 12px; padding: 10px; font-size: 14px;
  font-weight: 600; cursor: pointer; }
.login-line { font-size: 12px; color: #86868b; margin-bottom: 16px; }
.login-line.ok { color: #34a853; }
.foot { margin-top: 24px; font-size: 12px; color: #aeaeb2; line-height: 1.7; }
.foot a { color: #b8325c; text-decoration: none; }
details { margin-top: 14px; font-size: 12px; color: #86868b; }
details input { width: 100%; margin-top: 8px; border: 1.5px solid #e5e5ea; border-radius: 8px;
  padding: 8px; font-size: 12px; outline: none; }
details button { min-height:44px; margin-top: 8px; border: 0; background: #fff1f5; color: #b8325c;
  border-radius: 8px; padding: 8px 14px; font-size: 12px; cursor: pointer; }
.brand { display:flex; align-items:center; gap:12px; margin-bottom:20px; }
.mark { width:44px; height:44px; display:grid; place-items:center; border-radius:13px;
  color:#fff; background:#c43e69; font:800 20px/1 "Segoe UI",sans-serif; }
.brand h1 { margin:0; }
.brand .sub { margin:3px 0 0; }
.field-label { display:block; margin:0 0 8px; font-size:13px; font-weight:700; }
.helper { margin:7px 2px 0; color:#6e6e73; font-size:12px; line-height:1.55; }
.section-label { margin:20px 0 9px; color:#6e6e73; font-size:12px; font-weight:700; }
.mode { min-height:76px; background:#fff; color:#1d1d1f; font-family:inherit; }
.mode svg { display:block; width:21px; height:21px; margin:0 auto 6px; }
.mode small { display:block; margin-top:3px; color:#86868b; }
.mode:focus-visible,button:focus-visible,summary:focus-visible,a:focus-visible,textarea:focus-visible {
  outline:3px solid rgba(251,114,153,.34); outline-offset:2px; }
.locations { display:grid; gap:9px; }
.location { min-height:54px; display:flex; align-items:center; gap:10px; padding:8px 9px 8px 13px;
  border:1.5px solid #e5e5ea; border-radius:12px; background:#fafafa; }
.location svg { flex:0 0 auto; width:20px; height:20px; color:#86868b; }
.location-copy { flex:1; min-width:0; }
.location-copy strong { display:block; font-size:12px; }
.location-path { display:block; overflow:hidden; color:#6e6e73; font-size:11px;
  text-overflow:ellipsis; white-space:nowrap; }
.choose { flex:0 0 auto; min-height:40px; padding:7px 12px; border:1px solid #e5e5ea;
  border-radius:999px; color:#1d1d1f; background:#fff; cursor:pointer; font:600 12px inherit; }
.notice { display:none; margin-top:12px; padding:10px 12px; border:1px solid #ffd1df;
  border-radius:10px; color:#9b3656; background:#fff5f8; font-size:12px; }
.notice.show { display:block; }
.queue-panel { display:none; margin-top:16px; padding:13px; border:1px solid #e5e5ea;
  border-radius:12px; background:#fafafa; }
.queue-panel.show { display:block; }
.queue-head { display:flex; justify-content:space-between; gap:10px; font-size:12px; }
.queue-head span { color:#d94f79; }
.queue-list { margin:8px 0 0; padding:0; list-style:none; font-size:11px; color:#6e6e73; }
.queue-list li { display:flex; gap:8px; align-items:center; min-height:27px;
  border-top:1px solid #ececf0; }
.queue-list li:first-child { border-top:0; }
.queue-state { flex:0 0 auto; color:#d94f79; font-weight:700; }
.queue-link { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.history-label { margin-top:12px; color:#86868b; font-size:10px; font-weight:700; }
.history-ok { color:#26884f; }
.history-error { color:#c62828; }
@media (max-width:520px) {
  body { padding:20px 12px; }
  .card { padding:22px 18px; border-radius:18px; }
  .modes { display:grid; grid-template-columns:1fr; }
  .mode { min-height:54px; display:grid; grid-template-columns:28px 1fr;
    grid-template-rows:auto auto; align-items:center; text-align:left; }
  .mode svg { grid-row:1/3; margin:0; }
  .mode small { margin:0; }
}
@media (prefers-reduced-motion:reduce) {
  *,*::before,*::after { transition:none!important; scroll-behavior:auto!important; }
}
</style></head><body>
<div class="card">
  <header class="brand">
    <div class="mark" aria-hidden="true">B</div>
    <div><h1>B站提取小助手</h1>
    <div class="sub">批量提视频或音频，在后台安静排队</div></div>
  </header>
  <div class="login-line" id="loginLine">正在看登录状态…</div>
  <label class="field-label" for="link">B 站视频链接</label>
  <textarea id="link" placeholder="每行一个链接；支持 BV、bilibili.com 和 b23.tv 短链"></textarea>
  <p class="helper">可以一次贴多条；第一条进行时仍能继续加入，助手会按顺序处理。</p>
  <div class="section-label">保存格式</div>
  <div class="modes" role="group" aria-label="选择保存格式">
    <button class="mode on" type="button" data-m="video" aria-pressed="true">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="3"/><path d="m10 9 5 3-5 3Z"/></svg>
      视频<small>最高清档</small>
    </button>
    <button class="mode" type="button" data-m="m4a" aria-pressed="false">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M9 18V5l10-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="16" cy="16" r="3"/></svg>
      M4A<small>原音质·秒转</small>
    </button>
    <button class="mode" type="button" data-m="mp3" aria-pressed="false">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M4 15v-3a8 8 0 0 1 16 0v3"/><path d="M18 19h-1v-6h3v4a2 2 0 0 1-2 2ZM6 19H5a2 2 0 0 1-2-2v-4h3Z"/></svg>
      MP3<small>兼容性最好</small>
    </button>
  </div>
  <div class="section-label">本批保存位置</div>
  <div class="locations">
    <div class="location">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M3 6.5A2.5 2.5 0 0 1 5.5 4H10l2 2h6.5A2.5 2.5 0 0 1 21 8.5v8a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 16.5Z"/></svg>
      <div class="location-copy"><strong>下载文件夹</strong><span class="location-path" id="downloadDir"></span></div>
      <button class="choose" id="chooseDownload" type="button">更换</button>
    </div>
  </div>
  <p class="helper">切换只影响之后加入的任务；已经排队的任务会留在原文件夹。</p>
  <label class="opt"><input type="checkbox" id="grav">同时复制到 Gravity 媒体库</label>
  <div class="location" id="gravityLocation">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M3 6.5A2.5 2.5 0 0 1 5.5 4H10l2 2h6.5A2.5 2.5 0 0 1 21 8.5v8a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 16.5Z"/></svg>
    <div class="location-copy"><strong>Gravity 媒体库</strong><span class="location-path" id="gravityDir">尚未设置</span></div>
    <button class="choose" id="chooseGravity" type="button">设置</button>
  </div>
  <button class="go" id="go">加入提取队列</button>
  <div class="notice" id="notice" role="status" aria-live="polite"></div>
  <div class="stat" id="statusWrap" role="status" aria-live="polite"><span class="qb" id="qb"></span><span id="stat"></span></div>
  <div class="bar" id="bar"><i id="fill"></i></div>
  <button class="pause" id="pauseBtn" hidden>暂停下载</button>
  <section class="queue-panel" id="queuePanel" aria-labelledby="queueTitle">
    <div class="queue-head"><strong id="queueTitle">后台队列</strong><span id="queueCount"></span></div>
    <ul class="queue-list" id="queueList"></ul>
    <div class="history-label" id="historyLabel" hidden>最近完成</div>
    <ul class="queue-list" id="historyList"></ul>
  </section>
  <details>
    <summary>高级:登录后视频可拿 1080P(不填最高 720P)</summary>
    <input id="sess" type="password" autocomplete="off" placeholder="从浏览器 Cookie 里复制 SESSDATA 的值贴到这里">
    <button id="saveSess">保存</button>
  </details>
  <div class="foot">下载的内容仅供自己学习使用,别外传哦。<br>
  文件夹:<a href="#" id="openDir">打开「下载」文件夹</a></div>
</div>
<script>
let mode = "video", pausedNow = false, submitting = false;
const $ = (id) => document.getElementById(id);
const stat = $("stat"), bar = $("bar"), fill = $("fill"), go = $("go"),
      qb = $("qb"), loginLine = $("loginLine"), pauseBtn = $("pauseBtn");

document.querySelectorAll(".mode").forEach((button) => {
  button.addEventListener("click", () => {
    document.querySelectorAll(".mode").forEach((item) => {
      item.classList.remove("on");
      item.setAttribute("aria-pressed", "false");
    });
    button.classList.add("on");
    button.setAttribute("aria-pressed", "true");
    mode = button.dataset.m;
  });
});

async function refreshLogin() {
  try {
    const d = await (await fetch("/api/checklogin")).json();
    loginLine.textContent = d.isLogin
      ? "已同步登录身份：" + d.uname + "（视频可提 1080P 档）"
      : "未同步登录身份；使用浏览器插件可自动带上登录状态";
    loginLine.className = "login-line" + (d.isLogin ? " ok" : "");
  } catch (_) { loginLine.textContent = ""; }
}

async function loadSettings() {
  try {
    const d = await (await fetch("/api/settings")).json();
    $("downloadDir").textContent = d.download_dir;
    $("downloadDir").title = d.download_dir;
    $("gravityDir").textContent = d.gravity_dir || "尚未设置";
    $("gravityDir").title = d.gravity_dir || "";
    $("grav").disabled = !d.gravity_dir;
    if (!d.gravity_dir) $("grav").checked = false;
  } catch (_) {}
}

function folderLabel(path) {
  const parts = String(path || "").split(/[\\\\/]/).filter(Boolean);
  return parts[parts.length - 1] || "默认位置";
}

function linkLabel(link) {
  const bvid = String(link || "").match(/BV[0-9A-Za-z]{10}/i);
  if (bvid) return bvid[0];
  try { return new URL(link).pathname.split("/").filter(Boolean).pop() || link; }
  catch (_) { return link; }
}

function renderQueue(d) {
  const pending = Array.isArray(d.pending) ? d.pending : [];
  const history = Array.isArray(d.history) ? d.history : [];
  $("queuePanel").classList.toggle("show", !!(d.worker_active || pending.length || history.length));
  $("queueCount").textContent = d.worker_active
    ? `正在处理 1 条 · 等待 ${pending.length} 条`
    : pending.length ? `等待 ${pending.length} 条` : "队列空闲";
  $("queueList").innerHTML = "";
  pending.forEach((job, index) => {
    const li = document.createElement("li");
    const state = document.createElement("span");
    state.className = "queue-state";
    state.textContent = `等待 ${index + 1}`;
    const label = document.createElement("span");
    label.className = "queue-link";
    label.textContent = `${linkLabel(job.link)} · ${job.mode.toUpperCase()} → ${folderLabel(job.download_dir)}`;
    label.title = `${job.link}\\n保存到：${job.download_dir}`;
    li.append(state, label);
    $("queueList").appendChild(li);
  });
  $("historyLabel").hidden = !history.length;
  $("historyList").innerHTML = "";
  history.slice(0, 5).forEach((job) => {
    const li = document.createElement("li");
    const state = document.createElement("span");
    state.className = `queue-state ${job.state === "done" ? "history-ok" : "history-error"}`;
    state.textContent = job.state === "done" ? "完成" : "失败";
    const label = document.createElement("span");
    label.className = "queue-link";
    label.textContent = `${job.title || linkLabel(job.link)} → ${folderLabel(job.download_dir)}`;
    label.title = job.detail || job.link;
    li.append(state, label);
    $("historyList").appendChild(li);
  });
}

function render(d) {
  stat.textContent = (d.title ? "「" + d.title + "」 " : "") + (d.detail || "");
  $("statusWrap").className = "stat" +
    (d.state === "done" ? " done" : d.state === "error" ? " err" : "");
  if (d.quality) {
    qb.textContent = d.quality;
    qb.style.display = "inline-block";
  } else {
    qb.style.display = "none";
  }
  bar.style.display = d.state && d.state !== "idle" ? "block" : "none";
  fill.style.width = (d.progress || 0) + "%";
  pauseBtn.hidden = d.state !== "working";
  pausedNow = !!d.paused;
  pauseBtn.textContent = pausedNow ? "继续下载" : "暂停下载";
  go.disabled = submitting;
  renderQueue(d);
}

async function poll() {
  try { render(await (await fetch("/api/status")).json()); }
  catch (_) {
    stat.textContent = "联系不上本地助手，请重新启动程序。";
    $("statusWrap").className = "stat err";
  }
}

go.addEventListener("click", async () => {
  const link = $("link").value.trim();
  if (!link) {
    $("notice").className = "notice show";
    $("notice").textContent = "请先贴入至少一个 B 站视频链接。";
    $("link").focus();
    return;
  }
  submitting = true;
  go.disabled = true;
  $("notice").className = "notice show";
  $("notice").textContent = "正在把链接交给本地助手…";
  try {
    const response = await fetch("/api/extract", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({link, mode, gravity: $("grav").checked}),
    });
    const data = await response.json();
    if (!data.ok) throw new Error(data.msg || "没能加入队列");
    $("notice").textContent = data.msg || `已加入 ${data.added || 0} 条`;
    if (data.added) $("link").value = "";
    await poll();
  } catch (error) {
    $("notice").textContent = error.message || "没能加入提取队列。";
  } finally {
    submitting = false;
    go.disabled = false;
  }
});

pauseBtn.addEventListener("click", async () => {
  pausedNow = !pausedNow;
  pauseBtn.textContent = pausedNow ? "继续下载" : "暂停下载";
  await fetch("/api/pause", { method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ pause: pausedNow }) });
});

$("saveSess").addEventListener("click", async () => {
  await fetch("/api/sessdata", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({sessdata: $("sess").value.trim()}),
  });
  stat.textContent = "登录信息已保存,正在验证…";
  refreshLogin();
});

async function choose(kind) {
  const id = kind === "gravity" ? "chooseGravity" : "chooseDownload";
  const button = $(id);
  button.disabled = true;
  button.textContent = "选择窗口已打开";
  try {
    const data = await (await fetch(`/api/choosedir?kind=${kind}`, {method:"POST"})).json();
    if (data.ok) await loadSettings();
  } finally {
    button.disabled = false;
    button.textContent = kind === "gravity" ? "设置" : "更换";
  }
}

$("chooseDownload").addEventListener("click", () => choose("download"));
$("chooseGravity").addEventListener("click", () => choose("gravity"));
$("openDir").addEventListener("click", (event) => {
  event.preventDefault();
  fetch("/api/opendir").catch(() => {});
});

refreshLogin();
loadSettings();
poll();
setInterval(poll, 800);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_text(self, body, ctype="application/json", status=200):
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def send_json(self, data, status=200):
        self.send_text(json.dumps(data, ensure_ascii=False), status=status)

    def read_body(self):
        length = min(int(self.headers.get("Content-Length") or 0), 1024 * 1024)
        return self.rfile.read(length).decode("utf-8", "replace")

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path in ("/", "/index.html"):
            self.send_text(PAGE, "text/html")
        elif path == "/api/status":
            self.send_json(queue_snapshot())
        elif path == "/api/settings":
            self.send_json({
                "download_dir": DOWNLOAD_DIR,
                "gravity_dir": GRAVITY_FOCUS_DIR,
                "version": APP_VERSION,
            })
        elif path == "/api/opendir":
            os.makedirs(DOWNLOAD_DIR, exist_ok=True)
            os.startfile(DOWNLOAD_DIR)
            self.send_json({"ok": True})
        elif path == "/api/checklogin":
            # 拿 nav 接口验真:SESSDATA 有效会返回 isLogin+用户名,这是"确保填进去了"的铁证
            try:
                raw = curl_text("https://api.bilibili.com/x/web-interface/nav",
                                cookies=cookie_header())
                d = json.loads(raw).get("data") or {}
                self.send_json({
                    "isLogin": bool(d.get("isLogin")),
                    "uname": d.get("uname", ""),
                    "vip": bool((d.get("vipStatus") or 0)),
                })
            except Exception:
                self.send_json({"isLogin": False, "uname": ""})
        else:
            self.send_json({"ok": False, "msg": "not found"}, 404)

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        raw = self.read_body()
        if path == "/api/extract":
            try:
                data = json.loads(raw or "{}")
                self.send_json(enqueue(
                    data.get("link", ""),
                    data.get("mode", "video"),
                    bool(data.get("gravity")),
                ))
            except json.JSONDecodeError:
                self.send_json({"ok": False, "msg": "请求格式不对"}, 400)
            except ValueError as error:
                self.send_json({"ok": False, "msg": str(error)}, 400)
        elif path == "/api/sessdata":
            if self.headers.get_content_type() != "application/json":
                self.send_json({"ok": False, "msg": "请求格式不对"}, 415)
                return
            try:
                value = str(json.loads(raw or "{}").get("sessdata") or "").strip()
            except json.JSONDecodeError:
                self.send_json({"ok": False, "msg": "请求格式不对"}, 400)
                return
            if len(value) > 4096 or "\r" in value or "\n" in value:
                self.send_json({"ok": False, "msg": "登录信息格式不对"}, 400)
                return
            os.makedirs(DATA_DIR, exist_ok=True)
            temp = SESSDATA_FILE + ".tmp"
            with open(temp, "w", encoding="utf-8") as handle:
                handle.write(value)
            os.replace(temp, SESSDATA_FILE)
            self.send_json({"ok": True})
        elif path == "/api/pause":
            try:
                data = json.loads(raw or "{}")
            except json.JSONDecodeError:
                data = {}
            CONTROL["pause"] = bool(data.get("pause"))
            set_task(paused=CONTROL["pause"])
            process = CONTROL.get("process")
            if CONTROL["pause"] and process and process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    pass
            self.send_json({"ok": True, "paused": CONTROL["pause"]})
        elif path == "/api/choosedir":
            kind = urllib.parse.parse_qs(parsed.query).get("kind", ["download"])[0]
            try:
                if kind == "gravity":
                    selected = choose_folder(
                        GRAVITY_FOCUS_DIR or DOWNLOAD_DIR,
                        "选择 Gravity 专注媒体库文件夹",
                    )
                    if selected:
                        save_settings(gravity_dir=selected)
                else:
                    selected = choose_folder(DOWNLOAD_DIR, "选择 B 站内容保存到哪里")
                    if selected:
                        save_settings(download_dir=selected)
                self.send_json({
                    "ok": bool(selected),
                    "cancelled": not bool(selected),
                    "download_dir": DOWNLOAD_DIR,
                    "gravity_dir": GRAVITY_FOCUS_DIR,
                })
            except (OSError, subprocess.SubprocessError) as error:
                self.send_json({"ok": False, "msg": "没能打开文件夹选择器：" + str(error)}, 500)
        else:
            self.send_json({"ok": False, "msg": "not found"}, 404)


def main():
    if not acquire_instance_mutex():
        if "--no-browser" not in sys.argv:
            os.startfile("http://localhost:%d" % PORT)
        return
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as error:
        if getattr(error, "winerror", None) == 10048 or getattr(error, "errno", None) in (98, 10048):
            if "--no-browser" not in sys.argv:
                os.startfile("http://localhost:%d" % PORT)
            return
        raise
    print("%s %s 已启动：http://localhost:%d" % (APP_NAME, APP_VERSION, PORT))
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: os.startfile("http://localhost:%d" % PORT)).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
