const { app, BrowserWindow, ipcMain, screen, globalShortcut, Tray, Menu, nativeImage, Notification, clipboard } = require('electron');
const path = require('path');
const http = require('http');
const https = require('https');

let mainWin = null;
let tray = null;
let currentMode = 'pill';
let isQuitting = false;
let currentShortcut = 'Alt+Shift+W';

const MODE_SIZES = {
  pill: { width: 328, height: 48, minWidth: 280, minHeight: 44 },
  hud: { width: 460, height: 640, minWidth: 380, minHeight: 460 },
  console: { width: 1080, height: 740, minWidth: 820, minHeight: 560 },
};

function createTrayIcon() {
  // Windows nativeImage cannot decode the renderer's inline SVG.
  return nativeImage.createFromPath(path.join(__dirname, 'tray.png'));
}

function positionWindowForMode(mode, dockCorner = 'bottom-right') {
  if (!mainWin || mainWin.isDestroyed()) return;
  const spec = MODE_SIZES[mode] || MODE_SIZES.pill;
  const display = screen.getPrimaryDisplay();
  const wa = display.workArea;
  const margin = 16;

  let x = wa.x + wa.width - spec.width - margin;
  let y = wa.y + wa.height - spec.height - margin;

  if (mode === 'console') {
    x = Math.round(wa.x + (wa.width - spec.width) / 2);
    y = Math.round(wa.y + (wa.height - spec.height) / 2);
  } else if (dockCorner === 'top-right') {
    y = wa.y + margin;
  } else if (dockCorner === 'top-left') {
    x = wa.x + margin;
    y = wa.y + margin;
  } else if (dockCorner === 'bottom-left') {
    x = wa.x + margin;
  }

  mainWin.setMinimumSize(spec.minWidth, spec.minHeight);
  mainWin.setResizable(mode !== 'pill');
  mainWin.setBounds({ x, y, width: spec.width, height: spec.height }, true);
}

function registerToggleShortcut(acc) {
  try {
    globalShortcut.unregisterAll();
    if (acc && acc.trim()) {
      globalShortcut.register(acc.trim(), () => {
        if (!mainWin || mainWin.isDestroyed()) return;
        if (mainWin.isVisible()) {
          if (currentMode === 'pill') {
            currentMode = 'hud';
            positionWindowForMode('hud');
            mainWin.webContents.send('cortex-watch:mode', 'hud');
            mainWin.focus();
          } else {
            currentMode = 'pill';
            positionWindowForMode('pill');
            mainWin.webContents.send('cortex-watch:mode', 'pill');
          }
        } else {
          mainWin.show();
          mainWin.focus();
        }
      });
      currentShortcut = acc.trim();
    }
  } catch (e) {
    // ignore invalid accelerator
  }
}

function nodeHttpRequest(targetUrl, opts = {}) {
  return new Promise((resolve, reject) => {
    const u = new URL(targetUrl);
    const mod = u.protocol === 'https:' ? https : http;
    const req = mod.request(
      {
        hostname: u.hostname,
        port: u.port || (u.protocol === 'https:' ? 443 : 80),
        path: u.pathname + u.search,
        method: opts.method || 'GET',
        headers: { Accept: 'application/json', ...(opts.headers || {}) },
        timeout: opts.timeout || 35000,
      },
      (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf8');
          resolve({ status: res.statusCode || 0, ok: (res.statusCode || 0) >= 200 && (res.statusCode || 0) < 300, text });
        });
      }
    );
    req.on('error', reject);
    req.on('timeout', () => {
      req.destroy(new Error('Request timed out'));
    });
    if (opts.body) req.write(opts.body);
    req.end();
  });
}

async function resolveStartUrl(hubUrl, fallbackUrl, mode) {
  for (const base of [hubUrl, fallbackUrl]) {
    if (!base) continue;
    try {
      const r = await nodeHttpRequest(base.replace(/\/+$/, '') + '/api/cortex/watchdog/config', { timeout: 2500 });
      if (r.ok) {
        const u = new URL(base.replace(/\/+$/, '') + '/cortex-watch');
        u.searchParams.set('mode', mode);
        u.searchParams.set('hub', hubUrl);
        u.searchParams.set('fallback', fallbackUrl);
        return u.toString();
      }
    } catch (_) {}
  }
  return null;
}

async function createWindow() {
  const initialMode = process.env.CORTEX_WATCH_INITIAL_MODE || 'hud';
  currentMode = MODE_SIZES[initialMode] ? initialMode : 'hud';
  const spec = MODE_SIZES[currentMode];

  mainWin = new BrowserWindow({
    icon: createTrayIcon(),
    width: spec.width,
    height: spec.height,
    minWidth: spec.minWidth,
    minHeight: spec.minHeight,
    frame: false,
    transparent: true,
    backgroundColor: '#00000000',
    alwaysOnTop: true,
    skipTaskbar: false,
    resizable: currentMode !== 'pill',
    hasShadow: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });

  mainWin.setAlwaysOnTop(true, 'floating');
  positionWindowForMode(currentMode, 'bottom-right');

  const hub = process.env.CORTEX_WATCH_HUB_URL || 'http://127.0.0.1:18765';
  const fallback = process.env.CORTEX_WATCH_FALLBACK_URL || 'http://127.0.0.1:8765';
  mainWin.loadFile(path.join(__dirname, 'renderer', 'index.html'), { query: { mode: currentMode, hub, fallback } });

  if (process.env.CORTEX_WATCH_SHOT_PATH) {
    const shotPath = process.env.CORTEX_WATCH_SHOT_PATH;
    mainWin.webContents.on('did-finish-load', () => {
      setTimeout(async () => {
        try {
          const img = await mainWin.webContents.capturePage();
          require('fs').writeFileSync(shotPath, img.toPNG());
        } catch (_) {}
        if (process.env.CORTEX_WATCH_EXIT_AFTER_SHOT === '1') {
          isQuitting = true;
          app.quit();
        }
      }, 2800);
    });
  }

  mainWin.on('close', (e) => {
    if (!isQuitting) {
      e.preventDefault();
      mainWin.hide();
    }
  });
}

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (mainWin) {
      if (!mainWin.isVisible()) mainWin.show();
      mainWin.focus();
    }
  });

  app.whenReady().then(() => {
    createWindow();
    registerToggleShortcut(currentShortcut);

    tray = new Tray(createTrayIcon());
    tray.setToolTip('CortexWatch · 会话监控');
    const menu = Menu.buildFromTemplate([
      {
        label: '胶囊',
        click: () => {
          currentMode = 'pill';
          positionWindowForMode('pill');
          mainWin.show();
          mainWin.webContents.send('cortex-watch:mode', 'pill');
        },
      },
      {
        label: '悬窗',
        click: () => {
          currentMode = 'hud';
          positionWindowForMode('hud');
          mainWin.show();
          mainWin.webContents.send('cortex-watch:mode', 'hud');
        },
      },
      {
        label: '控制台',
        click: () => {
          currentMode = 'console';
          positionWindowForMode('console');
          mainWin.show();
          mainWin.webContents.send('cortex-watch:mode', 'console');
        },
      },
      { type: 'separator' },
      {
        label: '退出 CortexWatch',
        click: () => {
          isQuitting = true;
          app.quit();
        },
      },
    ]);
    tray.setContextMenu(menu);
    tray.on('click', () => {
      if (!mainWin) return;
      if (mainWin.isVisible()) mainWin.focus();
      else mainWin.show();
    });
  });

  ipcMain.handle('cw:set-mode', (_evt, { mode, dockCorner }) => {
    if (MODE_SIZES[mode]) {
      currentMode = mode;
      positionWindowForMode(mode, dockCorner || 'bottom-right');
    }
    return { ok: true, mode: currentMode };
  });

  ipcMain.handle('cw:set-window-prefs', (_evt, prefs = {}) => {
    if (!mainWin || mainWin.isDestroyed()) return { ok: false };
    if (typeof prefs.alwaysOnTop === 'boolean') {
      mainWin.setAlwaysOnTop(prefs.alwaysOnTop, 'floating');
    }
    if (typeof prefs.opacity === 'number') {
      mainWin.setOpacity(Math.max(0.35, Math.min(1.0, prefs.opacity)));
    }
    if (typeof prefs.shortcut === 'string' && prefs.shortcut.trim() !== currentShortcut) {
      registerToggleShortcut(prefs.shortcut);
    }
    return { ok: true };
  });

  ipcMain.handle('cw:notify', (_evt, { title, body }) => {
    try {
      if (Notification.isSupported()) {
        new Notification({ title: title || 'CortexWatch 违纪告警', body: body || '' }).show();
      }
    } catch (_) {}
    return { ok: true };
  });

  ipcMain.handle('cw:http-request', async (_evt, { url, opts }) => {
    try {
      return await nodeHttpRequest(url, opts || {});
    } catch (err) {
      return { status: 0, ok: false, text: String(err?.message || err) };
    }
  });

  ipcMain.handle('cw:copy-text', (_evt, text) => {
    clipboard.writeText(String(text || ''));
    return { ok: true };
  });

  ipcMain.handle('cw:hide', () => {
    if (mainWin && !mainWin.isDestroyed()) mainWin.hide();
    return { ok: true };
  });

  ipcMain.handle('cw:quit', () => {
    isQuitting = true;
    app.quit();
    return { ok: true };
  });

  app.on('will-quit', () => {
    globalShortcut.unregisterAll();
  });
}
