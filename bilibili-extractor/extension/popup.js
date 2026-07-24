/* 弹窗逻辑:自动同步登录 cookie → 一键把当前 B 站视频发给本地小助手提取。
   跑在扩展特权上下文,凭 host_permissions 直连 localhost:8766,不受 CORS 限制。 */
const HOST = "http://localhost:8766";
const stat = document.getElementById("stat");
const bar = document.getElementById("bar");
const fill = document.getElementById("fill");
const pageEl = document.getElementById("page");
const loginEl = document.getElementById("login");
const qb = document.getElementById("qb");
const pauseBtn = document.getElementById("pauseBtn");
const btns = ["video", "m4a", "mp3"].map((id) => document.getElementById(id));
let currentUrl = "";
let timer = null;
let pausedNow = false;

function setStat(text, cls) {
  stat.textContent = text;
  stat.className = "stat" + (cls ? " " + cls : "");
}

function setBusy(busy) {
  btns.forEach((b) => (b.disabled = busy));
}

async function helperAlive() {
  try {
    const r = await fetch(HOST + "/api/status");
    return r.ok ? r.json() : null;
  } catch (_) {
    return null;
  }
}

/* 每次打开弹窗都把最新 SESSDATA 同步过去——用户永远不用手动碰 cookie */
async function syncCookie() {
  try {
    const c = await chrome.cookies.get({ url: "https://www.bilibili.com", name: "SESSDATA" });
    if (c && c.value) {
      await fetch(HOST + "/api/sessdata", { method: "POST", body: c.value });
      return true;
    }
  } catch (_) {}
  return false;
}

function poll() {
  timer = setInterval(async () => {
    const d = await helperAlive();
    if (!d) return;
    setStat((d.title ? "「" + d.title + "」 " : "") + (d.detail || ""));
    if (d.quality) { qb.textContent = d.quality; qb.style.display = "inline-block"; }
    bar.style.display = "block";
    fill.style.width = (d.progress || 0) + "%";
    pauseBtn.hidden = d.state !== "working";
    pausedNow = !!d.paused;
    pauseBtn.textContent = pausedNow ? "▶ 继续下载" : "⏸ 暂停下载";
    if (d.state === "done") { setStat(d.detail, "done"); stopPoll(); }
    if (d.state === "error") { setStat(d.detail, "err"); stopPoll(); }
  }, 1000);
}

function stopPoll() {
  clearInterval(timer);
  setBusy(false);
  pauseBtn.hidden = true;
}

pauseBtn.onclick = async () => {
  pausedNow = !pausedNow;
  pauseBtn.textContent = pausedNow ? "▶ 继续下载" : "⏸ 暂停下载";
  await fetch(HOST + "/api/pause", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ pause: pausedNow }),
  }).catch(() => {});
};

document.getElementById("openDir").onclick = (e) => {
  e.preventDefault();
  fetch(HOST + "/api/opendir").catch(() => {});
};

/* 登录验真:同步完 cookie 后拿 nav 接口问一句"我是谁",答得上名字=身份真的填进去了 */
async function showLogin() {
  const synced = await syncCookie();
  try {
    const d = await (await fetch(HOST + "/api/checklogin")).json();
    if (d.isLogin) {
      loginEl.textContent = "✅ 登录身份已同步:" + d.uname + "(视频可提 1080P)";
      loginEl.className = "login ok";
      return;
    }
  } catch (_) {}
  loginEl.textContent = synced
    ? "⚠️ 同步了但B站不认,要不要重新登录一下B站?"
    : "⚠️ 没检测到B站登录,视频最高 720P";
  loginEl.className = "login";
}

async function extract(mode) {
  setBusy(true);
  setStat("发给小助手…");
  qb.style.display = "none";
  qb.textContent = "";
  const logged = await syncCookie();
  const r = await fetch(HOST + "/api/extract", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      link: currentUrl,
      mode: mode,
      gravity: document.getElementById("grav").checked,
    }),
  }).then((x) => x.json()).catch(() => null);
  if (!r) { setStat("联系不上小助手,先双击「双击启动.bat」", "err"); setBusy(false); return; }
  if (!r.ok) { setStat(r.msg || "小助手正忙", "err"); setBusy(false); return; }
  setStat(logged ? "已带上登录身份,开始提取…" : "开始提取(未检测到B站登录)…");
  poll();
}

btns.forEach((b) => (b.onclick = () => extract(b.id)));

(async () => {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  currentUrl = (tabs[0] && tabs[0].url) || "";
  const isBili = /bilibili\.com\/video\/|b23\.tv\//.test(currentUrl);
  pageEl.textContent = isBili
    ? "当前视频:" + (tabs[0].title || currentUrl).slice(0, 60)
    : "先打开一个 B 站视频页面再点我哦";
  if (!isBili) setBusy(true);

  const alive = await helperAlive();
  if (!alive) {
    setStat("小助手没在跑:先双击「双击启动.bat」", "err");
    setBusy(true);
    return;
  }
  showLogin();
  if (alive.state === "working") {
    setBusy(true);
    setStat("有任务正在跑,接上进度…");
    poll();
  }
})();
