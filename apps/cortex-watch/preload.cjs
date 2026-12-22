const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('cortexWatch', {
  isElectron: true,
  httpRequest: (url, opts) => ipcRenderer.invoke('cw:http-request', { url, opts }),
  setMode: (mode, dockCorner) => ipcRenderer.invoke('cw:set-mode', { mode, dockCorner }),
  setWindowPrefs: (prefs) => ipcRenderer.invoke('cw:set-window-prefs', prefs),
  notify: (title, body) => ipcRenderer.invoke('cw:notify', { title, body }),
  copyText: (text) => ipcRenderer.invoke('cw:copy-text', text),
  hideWindow: () => ipcRenderer.invoke('cw:hide'),
  quitApp: () => ipcRenderer.invoke('cw:quit'),
  onModeChange: (cb) => {
    const handler = (_evt, mode) => cb(mode);
    ipcRenderer.on('cortex-watch:mode', handler);
    return () => ipcRenderer.removeListener('cortex-watch:mode', handler);
  },
});
