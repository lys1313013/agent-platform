import { contextBridge, ipcRenderer } from 'electron';

const settingsPrefix = '--agent-settings-origin=';
const serverPrefix = '--agent-server-origin=';
const settings = process.argv.find(value => value.startsWith(settingsPrefix));
const server = process.argv.find(value => value.startsWith(serverPrefix));

if (process.isMainFrame && settings && location.protocol === 'agent-platform:' && location.host === 'desktop') {
  contextBridge.exposeInMainWorld('agentDesktopSettings', {
    backendOrigin: settings.slice(settingsPrefix.length),
    saveBackendOrigin: (address: string) => ipcRenderer.invoke('server:save', address),
  });
}
if (process.isMainFrame && server && location.origin === server.slice(serverPrefix.length)) {
  const listenForChat = (channel: 'chat:open' | 'chat:notice', callback: (pathname: string) => void) => {
    const listener = (_event: Electron.IpcRendererEvent, pathname: string) => callback(pathname);
    ipcRenderer.on(channel, listener);
    return () => { ipcRenderer.off(channel, listener); };
  };
  const desktop = {
    notifyChatComplete: (pathname: string) => ipcRenderer.send('chat:completed', pathname),
    onOpenChat: (callback: (pathname: string) => void) => listenForChat('chat:open', callback),
    onChatNotice: (callback: (pathname: string) => void) => listenForChat('chat:notice', callback),
  };
  contextBridge.exposeInMainWorld('agentDesktop', desktop);
  // Server-hosted pages can still be on the previous web release.
  contextBridge.exposeInMainWorld('aioDesktop', desktop);
}
