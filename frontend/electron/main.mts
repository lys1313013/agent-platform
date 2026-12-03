import { app, BrowserWindow, ipcMain, net, Notification, protocol, session, shell } from 'electron';
import { createHash, randomUUID } from 'node:crypto';
import { rename, rm, stat, writeFile } from 'node:fs/promises';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { normalizeBackendOrigin } from './server-origin.mjs';

const entry = 'aio://desktop/';
const conversationPath = /^\/(?:(?:portal\/)?agents\/[\w-]+\/)?chat\/[\w-]+\/?$/i;
const activeNotifications = new Set<Notification>();
const root = path.join(app.getAppPath(), 'dist');
const manifest = JSON.parse(readFileSync(path.join(app.getAppPath(), 'package.json'), 'utf8')) as { backendOrigin: unknown };
const defaultBackendOrigin = normalizeBackendOrigin(manifest.backendOrigin) ?? 'http://localhost:8100';
const serverSettingsPath = path.join(app.getPath('userData'), 'desktop-server.json');
let backendOrigin = readBackendOrigin();
let savingBackendOrigin = false;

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
  scheme: 'aio', privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true },
}]);

async function serveBundle(request: Request, policy: string): Promise<Response> {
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
  let file = path.resolve(root, '.' + pathname);
  if (!file.startsWith(root + path.sep) && file !== root) return new Response(null, { status: 404 });
  if (!(await stat(file).catch(() => null))?.isFile()) {
    // BrowserRouter owns document paths, including deep links and reloads.
    if (!request.headers.get('accept')?.includes('text/html')) return new Response(null, { status: 404 });
    file = path.join(root, 'index.html');
  }
  const resource = await net.fetch(pathToFileURL(file).href);
  const headers = new Headers(resource.headers);
  headers.set('Content-Security-Policy', policy);
  headers.set('X-Content-Type-Options', 'nosniff');
  return new Response(resource.body, { status: resource.status, headers });
}

function openWebLink(url: string) {
  if (URL.canParse(url) && ['https:', 'http:'].includes(new URL(url).protocol)) {
    void shell.openExternal(url).catch(console.error);
  }
}

function openWindow(url = entry) {
  const origin = backendOrigin;
  const partition = 'persist:server-' + createHash('sha256').update(origin).digest('hex');
  const desktopSession = session.fromPartition(partition);
  if (!desktopSession.protocol.isProtocolHandled('aio')) {
    const socketOrigin = origin.replace(/^http/, 'ws');
    const policy = [
      "default-src 'self'", "script-src 'self'", "style-src 'self' 'unsafe-inline'",
      `connect-src 'self' ${origin} ${socketOrigin}`,
      `img-src 'self' data: blob: https: ${origin}`, "font-src 'self' data:",
      `frame-src 'self' https: ${origin}`, "object-src 'none'", "base-uri 'self'",
    ].join('; ');
    desktopSession.protocol.handle('aio', request => serveBundle(request, policy));
    desktopSession.setPermissionRequestHandler((_contents, permission, respond, details) => {
      respond(permission === 'clipboard-sanitized-write' && details.requestingUrl.startsWith(entry));
    });
  }

  const window = new BrowserWindow({
    width: 1280, height: 840,
    webPreferences: {
      partition, sandbox: true, contextIsolation: true, nodeIntegration: false,
      preload: path.join(app.getAppPath(), 'preload.cjs'),
      additionalArguments: ['--aio-backend=' + origin],
    },
  });
  window.webContents.on('will-navigate', (event, target) => {
    if (!target.startsWith(entry)) {
      event.preventDefault();
      openWebLink(target);
    }
  });
  window.webContents.setWindowOpenHandler(({ url: target }) => {
    if (target.startsWith(entry)) openWindow(target);
    else openWebLink(target);
    return { action: 'deny' };
  });
  if (process.platform !== 'darwin') window.on('focus', () => window.flashFrame(false));
  void window.loadURL(url).catch(error => {
    if (!window.isDestroyed()) console.error(error);
  });
}

ipcMain.handle('server:save', async (event, address: unknown): Promise<string | null> => {
  const frame = event.senderFrame;
  if (!frame?.url.startsWith(entry) || frame !== event.sender.mainFrame) return '当前窗口无法修改服务器地址';

  const origin = normalizeBackendOrigin(address);
  if (!origin) return '请填写协议、主机和可选端口。远程服务使用 HTTPS，本机可用 HTTP。';
  if (savingBackendOrigin) return '正在保存服务器地址，请稍候再试';

  savingBackendOrigin = true;
  const tempPath = serverSettingsPath + '.' + randomUUID() + '.tmp';
  try {
    await writeFile(tempPath, JSON.stringify({ backendOrigin: origin }), { flag: 'wx', mode: 0o600 });
    await rename(tempPath, serverSettingsPath);
  } catch (error) {
    await rm(tempPath, { force: true }).catch(console.error);
    console.error('Could not save desktop server settings', error);
    return '无法保存服务器地址，请重试';
  } finally {
    savingBackendOrigin = false;
  }

  if (origin !== backendOrigin) {
    // A BrowserWindow cannot change its session partition after creation.
    const oldWindows = BrowserWindow.getAllWindows();
    backendOrigin = origin;
    openWindow();
    for (const notification of activeNotifications) notification.close();
    for (const window of oldWindows) window.destroy();
  }
  return null;
});

ipcMain.on('chat:completed', (event, pathname: unknown) => {
  const frame = event.senderFrame;
  if (!frame?.url.startsWith(entry) || frame !== event.sender.mainFrame
    || typeof pathname !== 'string' || !conversationPath.test(pathname)) return;
  const source = BrowserWindow.fromWebContents(event.sender);
  if (!source || (source.isFocused() && source.isVisible() && !source.isMinimized())) return;
  const origin = backendOrigin;

  const fallback = () => {
    if (source.isDestroyed()) return;
    source.webContents.send('chat:notice', pathname);
    if (source.isFocused()) return;
    if (app.dock) app.dock.bounce('informational');
    else source.flashFrame(true);
  };
  if (!Notification.isSupported()) return fallback();

  const notification = new Notification({ title: 'AIO Agent Platform', body: '智能体已回复，点击查看对话。' });
  activeNotifications.add(notification);
  const release = () => { activeNotifications.delete(notification); };
  notification.once('close', release);
  notification.once('click', () => {
    release();
    if (origin !== backendOrigin) return;
    if (source.isDestroyed()) {
      openWindow(new URL(pathname, entry).href);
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
  if (process.platform === 'win32') app.setAppUserModelId('dev.aio.agentplatform');
  openWindow();
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) openWindow();
  });
}).catch(error => {
  console.error(error);
  app.exit(1);
});
app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit();
});
