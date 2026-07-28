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
let validPage = false;
let submitting = false;
let localAlive = false;
let noticeUntil = 0;

function setStat(text, cls) {
  stat.textContent = text;
  stat.className = "stat" + (cls ? " " + cls : "");
}

function updateButtons() {
  btns.forEach((button) => {
    button.disabled = !validPage || !localAlive || submitting;
  });
}

async function helperAlive() {
  try {
    const r = await fetch(HOST + "/api/status");
    return r.ok ? r.json() : null;
  } catch (_) {
    return null;
  }
}

/* 每次打开弹窗都把最新 SESSDATA 同步过去——她永远不用手动碰 cookie */
async function syncCookie() {
  try {
    const c = await chrome.cookies.get({ url: "https://www.bilibili.com", name: "SESSDATA" });
    if (c && c.value) {
      await fetch(HOST + "/api/sessdata", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({sessdata: c.value}),
      });
      return true;
    }
  } catch (_) {}
  return false;
}

async function poll() {
  const d = await helperAlive();
  if (!d) {
    localAlive = false;
    updateButtons();
    return;
  }
  localAlive = true;
  updateButtons();
  const waiting = d.queue_count ? ` · 后面等待 ${d.queue_count} 条` : "";
  if (Date.now() >= noticeUntil) {
    setStat(
      (d.title ? "「" + d.title + "」 " : "") + (d.detail || "") + waiting,
      d.state === "done" ? "done" : d.state === "error" ? "err" : "",
    );
  }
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
}

pauseBtn.onclick = async () => {
  pausedNow = !pausedNow;
  pauseBtn.textContent = pausedNow ? "继续下载" : "暂停下载";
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
      loginEl.textContent = "登录身份已同步：" + d.uname + "（视频可提 1080P）";
      loginEl.className = "login ok";
      return;
    }
  } catch (_) {}
  loginEl.textContent = synced
    ? "已同步，但 B 站没有认出登录状态"
    : "未检测到 B 站登录，视频最高 720P";
  loginEl.className = "login";
}

async function extract(mode) {
  submitting = true;
  updateButtons();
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
  if (!r) {
    setStat("联系不上小助手，请先启动本地程序。", "err");
    submitting = false;
    localAlive = false;
    updateButtons();
    return;
  }
  if (!r.ok) {
    setStat(r.msg || "没能加入队列", "err");
    submitting = false;
    updateButtons();
    return;
  }
  submitting = false;
  updateButtons();
  noticeUntil = Date.now() + 2600;
  setStat(r.msg || (logged ? "已带上登录身份并加入队列" : "已加入队列"), "done");
  poll();
}

btns.forEach((b) => (b.onclick = () => extract(b.id)));

(async () => {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  currentUrl = (tabs[0] && tabs[0].url) || "";
  validPage = /bilibili\.com\/video\/|b23\.tv\//.test(currentUrl);
  pageEl.textContent = validPage
    ? "当前视频：" + (tabs[0].title || currentUrl).slice(0, 60)
    : "先打开一个 B 站视频页面再点我哦";

  const alive = await helperAlive();
  if (!alive) {
    localAlive = false;
    setStat("本地助手尚未启动。", "err");
    updateButtons();
    return;
  }
  localAlive = true;
  updateButtons();
  try {
    const settings = await (await fetch(HOST + "/api/settings")).json();
    const gravity = document.getElementById("grav");
    gravity.disabled = !settings.gravity_dir;
    if (!settings.gravity_dir) {
      gravity.checked = false;
      gravity.title = "请先在主页面设置 Gravity 媒体库文件夹";
    }
  } catch (_) {}
  showLogin();
  timer = setInterval(poll, 800);
  poll();
})();
