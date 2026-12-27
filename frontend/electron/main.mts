import { app, BrowserWindow, ipcMain, Menu, net, Notification, protocol, session, shell } from 'electron';
import type { MenuItemConstructorOptions } from 'electron';
import { createHash, randomUUID } from 'node:crypto';
import { rename, rm, stat, writeFile } from 'node:fs/promises';
import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { normalizeBackendOrigin } from './server-origin.mjs';

const settingsScheme = 'agent-platform';
const settingsEntry = `${settingsScheme}://desktop/`;
const settingsPartition = 'desktop-settings';
const settingsPolicy = [
  "default-src 'self'", "script-src 'self'", "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:", "connect-src 'none'", "object-src 'none'", "base-uri 'none'",
].join('; ');
const conversationPath = /^\/(?:(?:portal\/)?agents\/[\w-]+\/)?chat\/[\w-]+\/?$/i;
const activeNotifications = new Set<Notification>();
const serverWindows = new Map<BrowserWindow, string>();
const root = path.join(app.getAppPath(), 'dist');
const manifest = JSON.parse(readFileSync(path.join(app.getAppPath(), 'package.json'), 'utf8')) as {
  appId: string; backendOrigin: unknown;
};
const defaultBackendOrigin = normalizeBackendOrigin(manifest.backendOrigin) ?? 'http://localhost:1717';

// Electron derives both paths from the product name. Reuse existing profiles in
// place before creating any sessions. Never override an explicit profile.
const previousProfile = path.join(app.getPath('appData'), 'AIO Agent Platform');
function hasDesktopData(profile: string) {
  return existsSync(path.join(profile, 'desktop-server.json')) || existsSync(path.join(profile, 'Partitions'));
}
if (!app.commandLine.hasSwitch('user-data-dir') && !hasDesktopData(app.getPath('userData')) && hasDesktopData(previousProfile)) {
  app.setPath('userData', previousProfile);
  app.setPath('sessionData', previousProfile);
}

const serverSettingsPath = path.join(app.getPath('userData'), 'desktop-server.json');
let backendOrigin = readBackendOrigin();
let settingsWindow: BrowserWindow | undefined;
let connecting = false;

function readBackendOrigin() {
  try {
    const settings = JSON.parse(readFileSync(serverSettingsPath, 'utf8'));
    return normalizeBackendOrigin(settings?.backendOrigin) ?? defaultBackendOrigin;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT') {
      console.warn('Could not read desktop server settings. Using the bundled default.');
    }
    return defaultBackendOrigin;
  }
}

protocol.registerSchemesAsPrivileged([{
  scheme: settingsScheme, privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true },
}]);

async function serveSettings(request: Request): Promise<Response> {
  const url = new URL(request.url);
  if (url.host !== 'desktop' || request.method !== 'GET') return new Response(null, { status: 404 });
  let pathname: string;
  try {
    pathname = decodeURIComponent(url.pathname);
  } catch {
    return new Response(null, { status: 400 });
  }
  if (pathname.includes('\\') || pathname.includes('\0') || pathname.split('/').includes('..')) {
    return new Response(null, { status: 400 });
  }
  const file = path.resolve(root, pathname === '/' ? './index.html' : '.' + pathname);
  if (!file.startsWith(root + path.sep) && file !== root) return new Response(null, { status: 404 });
  if (!(await stat(file).catch(() => null))?.isFile()) {
    return new Response(null, { status: 404 });
  }
  const resource = await net.fetch(pathToFileURL(file).href);
  const headers = new Headers(resource.headers);
  headers.set('Content-Security-Policy', settingsPolicy);
  headers.set('X-Content-Type-Options', 'nosniff');
  return new Response(resource.body, { status: resource.status, headers });
}

function openWebLink(url: string) {
  if (URL.canParse(url) && ['https:', 'http:'].includes(new URL(url).protocol)) {
    void shell.openExternal(url).catch(console.error);
  }
}

function openSettings(failed = false) {
  if (settingsWindow) {
    settingsWindow.show();
    settingsWindow.focus();
    return;
  }

  const window = new BrowserWindow({
    width: 520, height: 380, minWidth: 440, minHeight: 340,
    title: '服务器地址',
    webPreferences: {
      partition: settingsPartition, sandbox: true, contextIsolation: true, nodeIntegration: false,
      preload: path.join(app.getAppPath(), 'preload.cjs'),
      additionalArguments: ['--agent-settings-origin=' + backendOrigin],
    },
  });
  settingsWindow = window;
  window.once('closed', () => { settingsWindow = undefined; });
  window.webContents.on('will-navigate', event => event.preventDefault());
  window.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  void window.loadURL(settingsEntry + (failed ? '?connection=failed' : '')).catch(console.error);
}

function sameOrigin(url: string, origin: string) {
  const target = URL.parse(url);
  return !!target && (target.protocol === 'https:' || target.protocol === 'http:')
    && target.origin === origin && !target.username && !target.password;
}

async function openServerWindow(origin: string, url = origin): Promise<boolean> {
  const partition = 'persist:server-' + createHash('sha256').update(origin).digest('hex');
  const desktopSession = session.fromPartition(partition);
  desktopSession.setPermissionRequestHandler((_contents, permission, respond, details) => {
    respond(permission === 'clipboard-sanitized-write' && sameOrigin(details.requestingUrl, origin));
  });

  const window = new BrowserWindow({
    width: 1280, height: 840, show: false,
    webPreferences: {
      partition, sandbox: true, contextIsolation: true, nodeIntegration: false,
      preload: path.join(app.getAppPath(), 'preload.cjs'),
      additionalArguments: ['--agent-server-origin=' + origin],
    },
  });
  serverWindows.set(window, origin);
  window.once('closed', () => { serverWindows.delete(window); });
  window.webContents.on('will-navigate', event => {
    if (!sameOrigin(event.url, origin)) {
      event.preventDefault();
      openWebLink(event.url);
    }
  });
  window.webContents.on('will-redirect', event => {
    if (event.isMainFrame && !sameOrigin(event.url, origin)) event.preventDefault();
  });
  window.webContents.setWindowOpenHandler(({ url: target }) => {
    if (sameOrigin(target, origin)) void openServerWindow(origin, target);
    else openWebLink(target);
    return { action: 'deny' };
  });
  if (process.platform !== 'darwin') window.on('focus', () => window.flashFrame(false));
  const timer = setTimeout(() => {
    if (!window.isDestroyed()) window.webContents.stop();
  }, 15000);
  try {
    await window.loadURL(url);
    if (window.isDestroyed()) return false;
    window.show();
    return true;
  } catch (error) {
    if (!window.isDestroyed()) {
      console.warn('Could not load the configured server page', error);
      // Keep a window alive until the caller can present the local settings.
      if (!settingsWindow && serverWindows.size === 1) openSettings(true);
      window.destroy();
    }
    return false;
  } finally {
    clearTimeout(timer);
  }
}

ipcMain.handle('server:save', async (event, address: unknown): Promise<string | null> => {
  const frame = event.senderFrame;
  if (event.sender !== settingsWindow?.webContents || !frame?.url.startsWith(settingsEntry)
    || frame !== event.sender.mainFrame) return '当前窗口无法修改服务器地址';

  const origin = normalizeBackendOrigin(address);
  if (!origin) return '请填写协议、主机和可选端口。远程服务使用 HTTPS，本机可用 HTTP。';
  if (connecting) return '正在连接服务器，请稍候再试';

  connecting = true;
  const editingWindow = settingsWindow;
  const tempPath = serverSettingsPath + '.' + randomUUID() + '.tmp';
  try {
    await writeFile(tempPath, JSON.stringify({ backendOrigin: origin }), { flag: 'wx', mode: 0o600 });
    await rename(tempPath, serverSettingsPath);
    const existing = [...serverWindows].find(([window, server]) => server === origin && window.isVisible())?.[0];
    backendOrigin = origin;
    if (!existing && !await openServerWindow(origin)) {
      return '地址已保存，暂时无法打开网页。请检查服务地址和网络后重试。';
    }
    const oldWindows = [...serverWindows].filter(([, server]) => server !== origin);
    for (const [window] of oldWindows) window.destroy();
    if (oldWindows.length) {
      for (const notification of activeNotifications) notification.close();
    }
    if (!editingWindow.isDestroyed()) editingWindow.close();
    existing?.focus();
    return null;
  } catch (error) {
    await rm(tempPath, { force: true }).catch(console.error);
    console.error('Could not save desktop server settings', error);
    return '无法保存服务器地址，请重试';
  } finally {
    connecting = false;
  }
});

ipcMain.on('chat:completed', (event, pathname: unknown) => {
  const frame = event.senderFrame;
  const source = BrowserWindow.fromWebContents(event.sender);
  const origin = source && serverWindows.get(source);
  if (!source || !origin || !frame || !sameOrigin(frame.url, origin) || frame !== event.sender.mainFrame
    || typeof pathname !== 'string' || !conversationPath.test(pathname)
    || (source.isFocused() && source.isVisible() && !source.isMinimized())) return;

  const fallback = () => {
    if (source.isDestroyed()) return;
    source.webContents.send('chat:notice', pathname);
    if (source.isFocused()) return;
    if (app.dock) app.dock.bounce('informational');
    else source.flashFrame(true);
  };
  if (!Notification.isSupported()) return fallback();

  const notification = new Notification({ title: app.getName(), body: '智能体已回复，点击查看对话。' });
  activeNotifications.add(notification);
  const release = () => { activeNotifications.delete(notification); };
  notification.once('close', release);
  notification.once('click', () => {
    release();
    if (source.isDestroyed()) {
      if (origin === backendOrigin) void openServerWindow(origin, new URL(pathname, origin).href);
      return;
    }
    if (source.isMinimized()) source.restore();
    source.show();
    source.focus();
    source.webContents.send('chat:open', pathname);
  });
  notification.once('failed', () => {
    release();
    fallback();
  });
  notification.show();
});

app.whenReady().then(() => {
  if (process.platform === 'win32') app.setAppUserModelId(manifest.appId);
  const localSession = session.fromPartition(settingsPartition);
  localSession.protocol.handle(settingsScheme, serveSettings);
  localSession.setPermissionRequestHandler((_contents, _permission, respond) => respond(false));
  const settingsItem: MenuItemConstructorOptions = {
    id: 'server-settings', label: '服务器地址…', accelerator: 'CmdOrCtrl+,', click: () => openSettings(),
  };
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    process.platform === 'darwin'
      ? { role: 'appMenu', submenu: [settingsItem, { type: 'separator' }, { role: 'quit' }] }
      : { label: '设置', submenu: [settingsItem] },
    { role: 'editMenu' }, { role: 'viewMenu' }, { role: 'windowMenu' },
  ]));
  void openServerWindow(backendOrigin);
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) void openServerWindow(backendOrigin);
  });
}).catch(error => {
  console.error(error);
  app.exit(1);
});
app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit();
});
