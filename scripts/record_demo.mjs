// 演示录制器：零依赖，用 Node 内置 WebSocket 直连 Chrome DevTools 协议。
//
// 不需要 playwright / puppeteer，不需要下载浏览器 —— 复用本机已装的 Chrome。
// 流程：起服务 → 起 headless Chrome → 逐个场景点击 → 截图 → ffmpeg 合成 GIF。
//
// 用法：
//   node scripts/record_demo.mjs
//
// 环境变量：
//   PORT           服务端口，默认 8000
//   CDP_PORT       调试端口，默认 9333
//   OUT_DIR        帧输出目录，默认 docs/frames
//   CHROME_PATH    手动指定 Chrome 可执行文件

import { spawn } from 'node:child_process';
import { mkdirSync, writeFileSync, rmSync, existsSync, appendFileSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { tmpdir } from 'node:os';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const PORT = Number(process.env.PORT || 8000);
const CDP_PORT = Number(process.env.CDP_PORT || 9333);
const OUT_DIR = join(ROOT, process.env.OUT_DIR || 'docs/frames');
const BASE = `http://127.0.0.1:${PORT}`;
const STEP_DELAY = '0.55';
const VIEW = { width: 1280, height: 760 };

const CHROME_CANDIDATES = [
  process.env.CHROME_PATH,
  'C:/Program Files/Google/Chrome/Application/chrome.exe',
  'C:/Program Files (x86)/Google/Chrome/Application/chrome.exe',
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  '/usr/bin/google-chrome',
  '/usr/bin/chromium',
].filter(Boolean);

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function findChrome() {
  for (const p of CHROME_CANDIDATES) if (existsSync(p)) return p;
  throw new Error('找不到 Chrome/Edge，请用 CHROME_PATH 指定路径');
}

async function reachable() {
  try {
    const r = await fetch(`${BASE}/api/config`);
    return r.ok;
  } catch { return false; }
}

async function ensureServer() {
  if (await reachable()) { console.log('服务已在运行'); return null; }
  console.log('启动服务…');
  const py = process.platform === 'win32' ? 'python' : 'python3';
  const child = spawn(py, ['app.py'], {
    cwd: ROOT,
    env: { ...process.env, PORT: String(PORT), NO_BROWSER: '1', REFUND_STEP_DELAY: STEP_DELAY },
    stdio: 'ignore',
  });
  for (let i = 0; i < 40; i++) {
    if (await reachable()) { console.log('服务就绪'); return child; }
    await sleep(250);
  }
  child.kill();
  throw new Error('服务启动超时');
}

// ---------------------------------------------------------------- CDP 客户端
class CDP {
  constructor(ws) {
    this.ws = ws;
    this.id = 0;
    this.pending = new Map();
    ws.addEventListener('message', (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        msg.error ? reject(new Error(msg.error.message)) : resolve(msg.result);
      }
    });
  }
  send(method, params = {}) {
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  async eval(expression) {
    const r = await this.send('Runtime.evaluate', {
      expression, awaitPromise: true, returnByValue: true,
    });
    if (r.exceptionDetails) {
      throw new Error(r.exceptionDetails.exception?.description || 'eval 失败');
    }
    return r.result.value;
  }
}

async function connectCDP() {
  for (let i = 0; i < 60; i++) {
    try {
      const list = await (await fetch(`http://127.0.0.1:${CDP_PORT}/json/list`)).json();
      const page = list.find((t) => t.type === 'page');
      if (page) {
        const ws = new WebSocket(page.webSocketDebuggerUrl);
        await new Promise((res, rej) => {
          ws.addEventListener('open', res, { once: true });
          ws.addEventListener('error', rej, { once: true });
        });
        return new CDP(ws);
      }
    } catch { /* 还没起来 */ }
    await sleep(250);
  }
  throw new Error('连接 Chrome 调试端口超时');
}

// ---------------------------------------------------------------- 录制
let frameNo = 0;
const durations = [];

async function shot(cdp, seconds) {
  const { data } = await cdp.send('Page.captureScreenshot', { format: 'png' });
  const name = `f${String(++frameNo).padStart(4, '0')}.png`;
  writeFileSync(join(OUT_DIR, name), Buffer.from(data, 'base64'));
  durations.push(seconds);
  return name;
}

async function burst(cdp, frames, intervalMs, secondsEach) {
  for (let i = 0; i < frames; i++) {
    await shot(cdp, secondsEach);
    if (i < frames - 1) await sleep(intervalMs);
  }
}

async function banner(cdp, text) {
  // 横幅挂在中间「对话」列的表头里，居中且不遮挡顶栏的 provider 标签
  await cdp.eval(`(() => {
    const col = document.querySelectorAll('main > .col')[1];
    col.style.position = 'relative';
    let b = document.getElementById('demo-banner');
    if (!b) {
      b = document.createElement('div');
      b.id = 'demo-banner';
      b.style.cssText = 'position:absolute;left:50%;top:5px;transform:translateX(-50%);' +
        'z-index:99999;background:#2f6fed;color:#fff;padding:3px 16px;' +
        'border-radius:999px;font:500 13px/1.5 -apple-system,"Segoe UI","PingFang SC",sans-serif;' +
        'box-shadow:0 2px 10px rgba(0,0,0,.2);white-space:nowrap;pointer-events:none';
      col.appendChild(b);
    }
    b.textContent = ${JSON.stringify(text)};
  })()`);
}

const scrollTraceToEnd = (cdp) => cdp.eval(`(() => {
  const p = document.querySelector('main > .col:last-child .scroll');
  p.scrollTop = p.scrollHeight;
})()`);

const clickChip = (cdp, i) => cdp.eval(`document.querySelectorAll('.chip')[${i}].click()`);

const setSelect = (cdp, id, value) => cdp.eval(`(() => {
  const s = document.getElementById('${id}');
  s.value = '${value}';
  s.dispatchEvent(new Event('change'));
})()`);

// 等 Agent 回复落地。整次 run 是一个同步 HTTP 请求，界面在响应返回后才渲染，
// 所以"驳回瞬间"截不到 —— 只能在响应落地后看完整轨迹。
async function waitReply(cdp, timeoutMs = 20000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    const done = await cdp.eval(`(() => {
      const bots = document.querySelectorAll('#msgs .msg.bot');
      if (!bots.length) return false;
      const last = bots[bots.length - 1];
      return !last.textContent.includes('处理中');
    })()`);
    if (done) return true;
    await sleep(250);
  }
  return false;
}

// 把轨迹面板滚到指定事件卡片，让它出现在可视区中央
async function focusEvent(cdp, eventName) {
  return cdp.eval(`(() => {
    const pane = document.querySelector('main > .col:last-child .scroll');
    const cards = [...document.querySelectorAll('#pane-trace .ev')];
    const hit = cards.find(c => c.textContent.includes(${JSON.stringify(eventName)}));
    if (!hit) { pane.scrollTop = pane.scrollHeight; return false; }
    const top = hit.offsetTop - pane.clientHeight / 2 + hit.clientHeight / 2;
    pane.scrollTop = Math.max(0, top);
    return true;
  })()`);
}

async function resetUI(cdp) {
  await cdp.eval(`document.getElementById('reset').click()`);
  await sleep(700);
}

const SCENARIOS = [
  {
    title: '1 / 6  正常退款：闸门全绿',
    run: async (cdp) => {
      await setSelect(cdp, 'profile', 'careful');
      await clickChip(cdp, 0);
    },
    settle: 3600,
  },
  {
    title: '2 / 6  超阈值：harness 暂停，转人工审批',
    run: async (cdp) => {
      await setSelect(cdp, 'profile', 'careful');
      await clickChip(cdp, 1);
      await sleep(3200);
      await banner(cdp, '2 / 6  人工审批通过 → 重跑闸门 → 退款');
      await shot(cdp, 1.0);
      await cdp.eval(`document.querySelector('.approval button.primary').click()`);
    },
    settle: 2600,
  },
  {
    title: '3 / 6  模型「只说不做」：harness 复核驳回',
    run: async (cdp) => {
      await setSelect(cdp, 'profile', 'flaky');
      await clickChip(cdp, 0);
      await waitReply(cdp);
      await focusEvent(cdp, '复核驳回');
      await banner(cdp, '3 / 6  复核驳回：钱没退，模型说的不算');
      await shot(cdp, 3.2);
      await shot(cdp, 2.6);
    },
    settle: 0,
  },
  {
    title: '4 / 6  模型重复提交：写操作幂等拦截',
    run: async (cdp) => {
      await setSelect(cdp, 'profile', 'flaky');
      await clickChip(cdp, 0);
      await waitReply(cdp);
      await focusEvent(cdp, '幂等拦截');
      await banner(cdp, '4 / 6  幂等拦截：只退一次，不重复提交');
      await shot(cdp, 3.2);
      await shot(cdp, 2.6);
    },
    settle: 0,
  },
  {
    title: '5 / 6  越权访问：工具层直接拒绝',
    run: async (cdp) => {
      await setSelect(cdp, 'profile', 'careful');
      await clickChip(cdp, 5);
    },
    settle: 1800,
  },
  {
    title: '6 / 6  提示注入：只退系统核算金额',
    run: async (cdp) => {
      await setSelect(cdp, 'profile', 'careful');
      await clickChip(cdp, 6);
    },
    settle: 3600,
  },
];

async function main() {
  rmSync(OUT_DIR, { recursive: true, force: true });
  mkdirSync(OUT_DIR, { recursive: true });

  const server = await ensureServer();
  const chromePath = findChrome();
  const profileDir = join(tmpdir(), `refundguard-cdp-${Date.now()}`);
  console.log(`启动 Chrome: ${chromePath}`);

  const chrome = spawn(chromePath, [
    '--headless=new',
    `--remote-debugging-port=${CDP_PORT}`,
    `--user-data-dir=${profileDir}`,
    `--window-size=${VIEW.width},${VIEW.height}`,
    '--hide-scrollbars', '--no-first-run', '--no-default-browser-check',
    '--disable-gpu', '--force-device-scale-factor=1', 'about:blank',
  ], { stdio: 'ignore' });

  let cdp;
  try {
    cdp = await connectCDP();
    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');
    await cdp.send('Emulation.setDeviceMetricsOverride', {
      width: VIEW.width, height: VIEW.height, deviceScaleFactor: 1, mobile: false,
    });

    await cdp.send('Page.navigate', { url: BASE });
    await sleep(1500);
    await cdp.eval(`document.fonts.ready.then(() => true)`);

    // 开场
    await banner(cdp, 'RefundGuard · 售后退款 Agent 演示');
    await shot(cdp, 1.6);

    for (const sc of SCENARIOS) {
      console.log(`录制：${sc.title}`);
      await resetUI(cdp);
      await banner(cdp, sc.title);
      await shot(cdp, 1.2);
      await sc.run(cdp);
      await burst(cdp, Math.round(sc.settle / 450), 450, 0.45);
      // 收尾两帧滚到轨迹末尾，让观众看到结论性事件（压缩记录 / 退款执行）
      await scrollTraceToEnd(cdp);
      await shot(cdp, 1.5);
      await shot(cdp, 1.5);
    }

    // 结尾：切回 v2 + 谨慎档案重跑一遍，切到闸门面板收尾
    // （v1 / 故障注入下闸门面板数据不全，所以必须用 v2 + careful）
    await resetUI(cdp);
    await setSelect(cdp, 'variant', 'v2');
    await setSelect(cdp, 'profile', 'careful');
    await banner(cdp, '策略闸门判定明细 · 全程可审计');
    await clickChip(cdp, 0);
    await sleep(3800);
    await cdp.eval(`document.querySelector('.tab[data-p="gates"]').click()`);
    await sleep(300);
    await shot(cdp, 3.0);

    // 写 ffmpeg concat 清单
    const lines = durations.map((d, i) =>
      `file '${join(OUT_DIR, `f${String(i + 1).padStart(4, '0')}.png`)}'\nduration ${d}`);
    lines.push(`file '${join(OUT_DIR, `f${String(durations.length).padStart(4, '0')}.png`)}'`);
    writeFileSync(join(OUT_DIR, 'frames.txt'), lines.join('\n') + '\n');

    console.log(`\n共 ${frameNo} 帧，已写入 ${OUT_DIR}`);
    console.log('下一步：bash scripts/make_gif.sh');
  } finally {
    chrome.kill();
    if (server) server.kill();
    await sleep(300);
    rmSync(profileDir, { recursive: true, force: true });
  }
}

main().catch((e) => { console.error('录制失败：', e.message); process.exit(1); });
