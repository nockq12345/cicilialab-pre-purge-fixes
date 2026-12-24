const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('petHost', {
  setIgnoreMouse: (ignore) => ipcRenderer.send('set-ignore', !!ignore),
  resizeWindow: (w, h) => ipcRenderer.send('resize-window', w, h),
  // 2026-12-16：按气泡实际高度把窗口往上长，立绘不被框压住
  fitWindow: (glassH) => ipcRenderer.send('fit-window', Math.round(glassH || 0)),
  dragStart: () => ipcRenderer.send('drag-start'),
  dragEnd: () => ipcRenderer.send('drag-end'),
  setPetVisible: (show) => ipcRenderer.send('pet-visible', !!show),
  onCursor: (cb) => ipcRenderer.on('cursor', (_e, p) => { try { cb(p && p.x, p && p.y); } catch (err) {} }),
  onResized: (cb) => ipcRenderer.on('resized', (_e, d) => { try { cb(d && d.w, d && d.h); } catch (err) {} }),
  quit: () => ipcRenderer.send('quit'),
});
