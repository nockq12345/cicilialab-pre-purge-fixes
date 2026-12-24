// 桌宠主进程：透明置顶窗，贴右下角。
// 立绘区鼠标穿透（不挡游戏），玻璃输入框可以点。
const { app, BrowserWindow, ipcMain, screen, globalShortcut } = require('electron');

// 这台机器是多 GPU（5080 + 核显 + 两个虚拟显示器驱动），透明窗开着 GPU 加速时
// GPU 进程会反复退出（exit_code=143）→ 桌宠窗直接不显示。桌宠只是静态图和输入框，
// 关掉硬件加速即可，代价为零。
app.disableHardwareAcceleration();
const path = require('path');

const WIN_W = 560;
const WIN_H = 940;
let win = null;

function createWindow() {
  const { workArea } = screen.getPrimaryDisplay();
  const x = workArea.x + workArea.width - WIN_W - 12;
  const y = workArea.y + workArea.height - WIN_H - 8;

  win = new BrowserWindow({
    width: WIN_W,
    height: WIN_H,
    x,
    y,
    transparent: true,
    frame: false,
    resizable: false,
    movable: true,
    alwaysOnTop: true,
    skipTaskbar: true,
    hasShadow: false,
    focusable: true,
    title: 'AI 桌宠',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      backgroundThrottling: false,
    },
  });

  win.setAlwaysOnTop(true, 'screen-saver');
  win.setVisibleOnAllWorkspaces(true);
  win.loadFile(path.join(__dirname, 'index.html'));
  try {
    const fs = require('fs');
    const d = screen.getPrimaryDisplay();
    const line = JSON.stringify({ t: new Date().toISOString(), workArea: d.workArea, bounds: d.bounds, scale: d.scaleFactor, win: win.getBounds() }) + '\n';
    fs.appendFileSync('D:/xunlian/wt_home/state/pet_bounds.log', line);
  } catch (e) {}

  // 立绘区域默认穿透
  win.setIgnoreMouseEvents(true, { forward: true });

  // 失焦时重新置顶（游戏切回来会抢焦点）
  win.on('blur', () => {
    if (win && !win.isDestroyed()) {
      try { win.setAlwaysOnTop(true, 'screen-saver'); } catch (e) {}
    }
  });
}

// 2026-12-16：气泡长高时窗口往上长（底边不动），立绘保持原大小不被框压住。
// 窗口高 = 玻璃框高 + 立绘高（按当前缩放），超过工作区就封顶，气泡内部滚动。
const AVATAR_H = 880;
ipcMain.on('fit-window', (_e, glassH) => {
  if (!win || win.isDestroyed()) return;
  const b = win.getBounds();
  const scale = Math.max(0.55, Math.min(2.6, b.width / WIN_W));
  const { workArea } = screen.getPrimaryDisplay();
  let nh = Math.round(Math.max(360, Number(glassH || 0) + AVATAR_H * scale));
  nh = Math.min(nh, workArea.height - 8);
  if (Math.abs(nh - b.height) < 2) return;
  const bottom = b.y + b.height;
  let ny = bottom - nh;
  if (ny < workArea.y) ny = workArea.y;
  win.setBounds({ x: b.x, y: Math.round(ny), width: b.width, height: nh });
  try {
    require('fs').appendFileSync('D:/xunlian/wt_home/state/pet_bounds.log',
      JSON.stringify({ t: new Date().toISOString(), fit: { glassH: glassH, scale: scale },
        win: win.getBounds() }) + '\n');
  } catch (e) {}
});

// 2026-12-15：滚轮缩放 —— 窗口尺寸跟着变，底部中心锚点不动（立绘脚不漂）
ipcMain.on('resize-window', (_e, w, h) => {
  if (!win || win.isDestroyed()) return;
  const { workArea } = screen.getPrimaryDisplay();
  let nw = Math.max(280, Math.round(w));
  let nh = Math.max(360, Math.round(h));
  // 高宽同比例压到工作区内，避免超出屏幕
  const k = Math.min(1, workArea.width / nw, workArea.height / nh);
  nw = Math.max(240, Math.round(nw * k));
  nh = Math.max(320, Math.round(nh * k));
  const b = win.getBounds();
  const nx = Math.round(b.x + (b.width - nw) / 2);
  const ny = Math.round(b.y + b.height - nh);
  win.setBounds({ x: nx, y: ny, width: nw, height: nh });
  try { win.webContents.send('resized', { w: nw, h: nh }); } catch (e) {}
});

// 2026-12-15：拖动 —— 主进程按屏幕坐标移动，渲染进程只管发 mousedown / mouseup
let drag = null;
let dragTimer = null;
function stopDrag() {
  drag = null;
  if (dragTimer) { clearInterval(dragTimer); dragTimer = null; }
}
ipcMain.on('drag-start', () => {
  if (!win || win.isDestroyed()) return;
  drag = { cursor: screen.getCursorScreenPoint(), bounds: win.getBounds() };
  if (dragTimer) clearInterval(dragTimer);
  dragTimer = setInterval(() => {
    if (!drag || !win || win.isDestroyed()) return;
    const cur = screen.getCursorScreenPoint();
    const { workArea } = screen.getPrimaryDisplay();
    const b = drag.bounds;
    let nx = b.x + (cur.x - drag.cursor.x);
    let ny = b.y + (cur.y - drag.cursor.y);
    // 允许拖出屏幕边缘（打游戏时把她推到一边），但至少留 80px 在屏幕内能抓回来
    const KEEP = 80;
    nx = Math.max(workArea.x - b.width + KEEP, Math.min(workArea.x + workArea.width - KEEP, nx));
    ny = Math.max(workArea.y - b.height + KEEP, Math.min(workArea.y + workArea.height - KEEP, ny));
    win.setBounds({ x: Math.round(nx), y: Math.round(ny), width: b.width, height: b.height });
  }, 16);
});
ipcMain.on('drag-end', stopDrag);

ipcMain.on('pet-visible', (_e, show) => {
  if (!win || win.isDestroyed()) return;
  if (show) { try { win.showInactive(); } catch (e) {} }
  else { try { win.hide(); } catch (e) {} }
});

ipcMain.on('quit', () => app.quit());

// 2026-12-15：主进程轮询光标位置，告诉渲染进程「光标在窗口里的坐标」。
// 不能靠 setIgnoreMouseEvents(true,{forward:true})：窗口未聚焦时 Windows 不转发 mousemove，
// 游戏全屏时窗口永远没焦点 ⇒ 悬停检测失效 ⇒ 拖不动、滚轮收不到。
// 改成主进程 30ms 轮询，渲染进程用 elementFromPoint 判断是否在玻璃窗/立绘热区上。
let cursorTimer = null;
let ignoreState = true;
ipcMain.on('set-ignore', (_e, ignore) => {
  if (!win || win.isDestroyed()) return;
  ignoreState = !!ignore;
  if (ignoreState) win.setIgnoreMouseEvents(true, { forward: true });
  else win.setIgnoreMouseEvents(false);
});
function startCursorWatch() {
  if (cursorTimer) clearInterval(cursorTimer);
  cursorTimer = setInterval(() => {
    if (!win || win.isDestroyed() || win.isMinimized() || drag) return;
    const pt = screen.getCursorScreenPoint();
    const b = win.getBounds();
    if (pt.x < b.x || pt.x > b.x + b.width || pt.y < b.y || pt.y > b.y + b.height) {
      if (!ignoreState) {
        ignoreState = true;
        win.setIgnoreMouseEvents(true, { forward: true });
      }
      return;
    }
    try { win.webContents.send('cursor', { x: pt.x - b.x, y: pt.y - b.y }); } catch (e) {}
  }, 15);
}

app.whenReady().then(() => {
  createWindow();
  startCursorWatch();
  // Ctrl+Alt+H 显示/隐藏
  try {
    globalShortcut.register('Control+Alt+H', () => {
      if (!win || win.isDestroyed()) return;
      win.isVisible() ? win.hide() : win.showInactive();
    });
  } catch (e) {}
});

app.on('window-all-closed', () => app.quit());
