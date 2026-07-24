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
# 下载的东西放系统下载文件夹,符合直觉:Downloads\B站提取\
DOWNLOAD_DIR = os.path.join(os.path.expanduser("~"), "Downloads", "B站提取")
SESSDATA_FILE = os.path.join(BASE_DIR, "sessdata.txt")
# 可选:提取完成后额外复制一份到指定目录(比如你的媒体库)。
# 在同目录下建一个 copy_dir.txt 写入目标路径即可启用,留空/不建则不复制。
COPY_DIR_FILE = os.path.join(BASE_DIR, "copy_dir.txt")


def read_copy_dir():
    try:
        with open(COPY_DIR_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""
PORT = 8766
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

# ── 任务状态(单任务即可,一次提一个) ──────────────────────────────
TASK = {"state": "idle"}  # idle/working/done/error + 各种字段
TASK_LOCK = threading.Lock()
# 暂停开关:下载循环每半秒看一眼;暂停=杀掉当前 curl,续传(-C -)天然从断点接着跑
CONTROL = {"pause": False}


def set_task(**kw):
    with TASK_LOCK:
        TASK.update(kw)


def find_ffmpeg():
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
    try:
        with open(SESSDATA_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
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


def clean_name(title):
    s = re.sub(r'[\\/:*?"<>|\r\n]', "", title or "").strip()
    s = re.sub(r"\s+", " ", s)
    return s[:50] or "未命名"


def human_mb(n):
    return round(n / 1048576)


def curl_download(url, dest, expect_size, referer="https://www.bilibili.com/"):
    """断点续传下载:大文件被 CDN 掐断是常态,循环 -C - 续到齐为止。
    支持暂停:CONTROL['pause']=True 时杀掉 curl 原地等,恢复后从断点续。"""
    for _ in range(60):
        if CONTROL["pause"]:
            set_task(paused=True)
            while CONTROL["pause"]:
                time.sleep(0.5)
            set_task(paused=False)
        cmd = ["curl", "-s", "-C", "-", "--retry", "5", "--retry-all-errors",
               "-A", UA, "-H", "Referer: " + referer, "-o", dest, url]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        while proc.poll() is None:
            if CONTROL["pause"]:
                proc.kill()
                break
            time.sleep(0.5)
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
            word = "⏸ 已暂停" if paused else label
            set_task(progress=pct, detail="%s %d / %d MB" % (word, human_mb(size), human_mb(expect_size)))
            time.sleep(1)
    threading.Thread(target=run, daemon=True).start()


def do_extract(link, mode, to_gravity):
    try:
        CONTROL["pause"] = False
        set_task(state="working", progress=0, detail="解析链接…", title="", file="",
                 quality="", paused=False)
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
            dest = os.path.join(DOWNLOAD_DIR, "%s_%s.mp4" % (title, q))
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
            tmp = os.path.join(DOWNLOAD_DIR, "_%s_audio.m4s" % bvid)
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
                final = os.path.join(DOWNLOAD_DIR, title + ".mp3")
                subprocess.run([FFMPEG, "-y", "-i", tmp, "-b:a", "192k", final],
                               capture_output=True, timeout=1800)
            else:
                final = os.path.join(DOWNLOAD_DIR, title + ".m4a")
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
            copy_dir = read_copy_dir()
            if copy_dir and os.path.isdir(copy_dir):
                ext = os.path.splitext(final)[1]
                dst = os.path.join(copy_dir,
                                   "media_%d_%s%s" % (int(time.time() * 1000), title, ext))
                shutil.copy2(final, dst)
                note = "已额外复制到媒体库目录"
            else:
                note = "未配置媒体库目录(copy_dir.txt),只留在下载文件夹"
        set_task(state="done", progress=100, file=os.path.basename(final), paused=False,
                 detail="完成!在系统下载文件夹的「B站提取」里。" + note)
    except Exception as e:
        set_task(state="error", detail=str(e))


PAGE = """<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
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
textarea:focus { border-color: #6c5ce7; }
.modes { display: flex; gap: 8px; margin: 16px 0; }
.mode { flex: 1; border: 1.5px solid #e5e5ea; border-radius: 12px; padding: 10px 4px;
  text-align: center; font-size: 13px; cursor: pointer; user-select: none; transition: all .15s; }
.mode.on { border-color: #6c5ce7; background: #f3f1fd; color: #6c5ce7; font-weight: 600; }
.opt { display: flex; align-items: center; gap: 8px; font-size: 13px; color: #515154;
  margin-bottom: 20px; cursor: pointer; user-select: none; }
.opt input { accent-color: #6c5ce7; width: 16px; height: 16px; }
button.go { width: 100%; background: #6c5ce7; color: #fff; border: 0; border-radius: 12px;
  padding: 14px; font-size: 15px; font-weight: 600; cursor: pointer; }
button.go:disabled { background: #c9c4ee; cursor: default; }
.stat { margin-top: 20px; font-size: 13px; color: #515154; min-height: 20px; line-height: 1.6;
  word-break: break-all; }
.bar { height: 6px; background: #eee; border-radius: 3px; margin-top: 10px; overflow: hidden;
  display: none; }
.bar i { display: block; height: 100%; width: 0; background: #6c5ce7; border-radius: 3px;
  transition: width .5s; }
.done { color: #34a853; font-weight: 600; }
.err { color: #d93025; font-weight: 600; }
.qb { display: none; background: #f3f1fd; color: #6c5ce7; font-size: 12px; font-weight: 700;
  border-radius: 6px; padding: 2px 8px; margin-right: 6px; vertical-align: middle; }
button.pause { width: 100%; margin-top: 10px; background: #fff; color: #6c5ce7;
  border: 1.5px solid #6c5ce7; border-radius: 12px; padding: 10px; font-size: 14px;
  font-weight: 600; cursor: pointer; }
.login-line { font-size: 12px; color: #86868b; margin-bottom: 16px; }
.login-line.ok { color: #34a853; }
.foot { margin-top: 24px; font-size: 12px; color: #aeaeb2; line-height: 1.7; }
.foot a { color: #6c5ce7; text-decoration: none; }
details { margin-top: 14px; font-size: 12px; color: #86868b; }
details input { width: 100%; margin-top: 8px; border: 1.5px solid #e5e5ea; border-radius: 8px;
  padding: 8px; font-size: 12px; outline: none; }
details button { margin-top: 8px; border: 0; background: #f3f1fd; color: #6c5ce7;
  border-radius: 8px; padding: 6px 14px; font-size: 12px; cursor: pointer; }
</style></head><body>
<div class="card">
  <h1>B站提取小助手</h1>
  <div class="sub">贴链接,提视频或音频,存进「下载」文件夹</div>
  <div class="login-line" id="loginLine">正在看登录状态…</div>
  <textarea id="link" placeholder="把 B 站视频链接贴到这里(支持 b23.tv 短链)"></textarea>
  <div class="modes">
    <div class="mode on" data-m="video">🎬 提视频<br><small>最高清档</small></div>
    <div class="mode" data-m="m4a">🎵 提音频 m4a<br><small>原音质·秒转</small></div>
    <div class="mode" data-m="mp3">🎧 提音频 mp3<br><small>兼容最好</small></div>
  </div>
  <label class="opt"><input type="checkbox" id="grav">顺便复制一份到我的媒体库目录(需配置 copy_dir.txt)</label>
  <button class="go" id="go">开始提取</button>
  <div class="stat"><span class="qb" id="qb"></span><span id="stat"></span></div>
  <div class="bar" id="bar"><i id="fill"></i></div>
  <button class="pause" id="pauseBtn" hidden>⏸ 暂停下载</button>
  <details>
    <summary>高级:登录后视频可拿 1080P(不填最高 720P)</summary>
    <input id="sess" placeholder="从浏览器 Cookie 里复制 SESSDATA 的值贴到这里">
    <button id="saveSess">保存</button>
  </details>
  <div class="foot">下载的内容仅供自己学习使用,别外传哦。<br>
  文件夹:<a href="#" id="openDir">打开「下载」文件夹</a></div>
</div>
<script>
let mode = "video";
document.querySelectorAll(".mode").forEach(el => el.onclick = () => {
  document.querySelectorAll(".mode").forEach(x => x.classList.remove("on"));
  el.classList.add("on"); mode = el.dataset.m;
});
const stat = document.getElementById("stat"), bar = document.getElementById("bar"),
      fill = document.getElementById("fill"), go = document.getElementById("go"),
      qb = document.getElementById("qb"), loginLine = document.getElementById("loginLine");
let timer = null;
async function refreshLogin() {
  try {
    const d = await (await fetch("/api/checklogin")).json();
    loginLine.textContent = d.isLogin
      ? "✅ 已带上登录身份:" + d.uname + "(视频可提 1080P 档)"
      : "未带登录身份,视频最高 720P —— 装了浏览器插件的话,从插件点一次提取就自动同步";
    loginLine.className = "login-line" + (d.isLogin ? " ok" : "");
  } catch (_) { loginLine.textContent = ""; }
}
refreshLogin();
go.onclick = async () => {
  const link = document.getElementById("link").value.trim();
  if (!link) { stat.textContent = "先贴个链接呀"; return; }
  go.disabled = true; stat.parentElement.className = "stat"; stat.textContent = "开始…";
  qb.style.display = "none"; qb.textContent = "";
  bar.style.display = "block"; fill.style.width = "0";
  await fetch("/api/extract", { method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ link, mode, gravity: document.getElementById("grav").checked }) });
  timer = setInterval(poll, 1000);
};
const pauseBtn = document.getElementById("pauseBtn");
let pausedNow = false;
pauseBtn.onclick = async () => {
  pausedNow = !pausedNow;
  pauseBtn.textContent = pausedNow ? "▶ 继续下载" : "⏸ 暂停下载";
  await fetch("/api/pause", { method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ pause: pausedNow }) });
};
async function poll() {
  const d = await (await fetch("/api/status")).json();
  stat.textContent = (d.title ? "「" + d.title + "」 " : "") + (d.detail || "");
  if (d.quality) { qb.textContent = d.quality; qb.style.display = "inline-block"; }
  fill.style.width = (d.progress || 0) + "%";
  pauseBtn.hidden = d.state !== "working";
  pausedNow = !!d.paused;
  pauseBtn.textContent = pausedNow ? "▶ 继续下载" : "⏸ 暂停下载";
  if (d.state === "done") { stat.parentElement.className = "stat done"; finish(); }
  if (d.state === "error") { stat.parentElement.className = "stat err"; finish(); }
}
function finish() { clearInterval(timer); go.disabled = false; pauseBtn.hidden = true; }
document.getElementById("saveSess").onclick = async () => {
  await fetch("/api/sessdata", { method: "POST",
    body: document.getElementById("sess").value.trim() });
  stat.textContent = "登录信息已保存,正在验证…";
  refreshLogin();
};
document.getElementById("openDir").onclick = (e) => { e.preventDefault(); fetch("/api/opendir"); };
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, ctype="application/json"):
        raw = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/" or self.path.startswith("/index"):
            self._send(PAGE, "text/html")
        elif self.path == "/api/status":
            with TASK_LOCK:
                pub = {k: v for k, v in TASK.items() if not k.startswith("_")}
            self._send(json.dumps(pub))
        elif self.path == "/api/opendir":
            os.startfile(DOWNLOAD_DIR)
            self._send("{}")
        elif self.path == "/api/checklogin":
            # 拿 nav 接口验真:SESSDATA 有效会返回 isLogin+用户名,这是"确保填进去了"的铁证
            try:
                raw = curl_text("https://api.bilibili.com/x/web-interface/nav",
                                cookies=cookie_header())
                d = json.loads(raw).get("data") or {}
                self._send(json.dumps({
                    "isLogin": bool(d.get("isLogin")),
                    "uname": d.get("uname", ""),
                    "vip": bool((d.get("vipStatus") or 0)),
                }))
            except Exception:
                self._send(json.dumps({"isLogin": False, "uname": ""}))
        else:
            self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        if self.path == "/api/extract":
            with TASK_LOCK:
                busy = TASK.get("state") == "working"
            if busy:
                self._send(json.dumps({"ok": False, "msg": "上一个还在跑"}))
                return
            d = json.loads(raw or "{}")
            threading.Thread(
                target=do_extract,
                args=(d.get("link", ""), d.get("mode", "video"), bool(d.get("gravity"))),
                daemon=True).start()
            self._send(json.dumps({"ok": True}))
        elif self.path == "/api/sessdata":
            with open(SESSDATA_FILE, "w", encoding="utf-8") as f:
                f.write(raw.strip())
            self._send(json.dumps({"ok": True}))
        elif self.path == "/api/pause":
            d = json.loads(raw or "{}")
            CONTROL["pause"] = bool(d.get("pause"))
            set_task(paused=CONTROL["pause"])
            self._send(json.dumps({"ok": True, "paused": CONTROL["pause"]}))
        else:
            self.send_error(404)


def main():
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print("B站提取小助手跑起来了: http://localhost:%d" % PORT)
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: os.startfile("http://localhost:%d" % PORT)).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
