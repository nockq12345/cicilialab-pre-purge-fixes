// AI 陪伴 · 陪玩控制台（独立 Electron 应用）
// 负责拉起/复用 :8814 的 panel_server.py，然后加载控制台页面。
const { app, BrowserWindow } = require('electron');
const path = require('path');
const fs = require('fs');
const http = require('http');
const { spawn } = require('child_process');

// 这台机器多 GPU + 虚拟显示器，Electron 开硬件加速容易 GPU 进程退出；
// 控制台只是简单网页，软件渲染更稳。
app.disableHardwareAcceleration();

// 2026-12-16：只允许一个控制台实例，防止多点几下各起一个 panel_server（端口重复绑定、页面打不开）
const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
}
app.on('second-instance', () => {
  if (win) {
    if (win.isMinimized()) win.restore();
    win.focus();
  }
});

const HOME = 'D:\\xunlian\\wt_home';
const PY = 'D:\\PYTHON\\python.exe';
const SERVER = path.join(HOME, 'panel_server.py');
const PAGE = 'http://127.0.0.1:8814/';
const ICON = path.join(HOME, 'assets', 'cicilia.ico');
let win = null;
let serverProc = null;

function ping(timeout, cb) {
  const req = http.get('http://127.0.0.1:8814/api/status', { timeout }, (res) => {
    res.resume();
    cb(res.statusCode === 200);
  });
  req.on('error', () => cb(false));
  req.on('timeout', () => { req.destroy(); cb(false); });
}

function ensureServer(cb, tries = 0) {
  // /api/status 里要扫进程，偶尔超过 700ms；超时太短会让 Electron 误判服务没起而重复 spawn
  ping(3000, (ok) => {
    if (ok) return cb(true);
    if (tries === 0) {
      try {
        const out = fs.openSync(path.join(HOME, 'state', '_panel.log'), 'a');
        serverProc = spawn(PY, ['-I', '-X', 'utf8', SERVER], {
          cwd: HOME,
          windowsHide: true,
          stdio: ['ignore', out, out],
        });
        serverProc.on('exit', () => { serverProc = null; });
      } catch (e) {}
    }
    if (tries >= 25) return cb(false);
    setTimeout(() => ensureServer(cb, tries + 1), 300);
  });
}

function createWindow() {
  win = new BrowserWindow({
    width: 1120,
    height: 880,
    minWidth: 820,
    minHeight: 600,
    title: 'AI 陪伴 · 陪玩控制台',
    backgroundColor: '#0d1120',
    autoHideMenuBar: true,
    icon: ICON,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  win.setMenuBarVisibility(false);

  ensureServer((ok) => {
    if (!win || win.isDestroyed()) return;
    if (ok) {
      win.loadURL(PAGE);
    } else {
      const html = '<body style="margin:0;background:#0d1120;color:#e8eefc;font-family:Microsoft YaHei;padding:40px">'
        + '<h2>控制台后端没起来</h2><p>请检查 D:\\xunlian\\wt_home\\panel_server.py 和 :8814 端口。</p></body>';
      win.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(html));
    }
  });
}

app.whenReady().then(createWindow);

app.on('before-quit', () => {
  // 只关自己拉起的后端；如果它本来就在跑，不去动它
  if (serverProc && !serverProc.killed) {
    try { serverProc.kill(); } catch (e) {}
    serverProc = null;
  }
});

app.on('window-all-closed', () => app.quit());
