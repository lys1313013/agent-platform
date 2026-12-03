import { contextBridge, ipcRenderer } from 'electron';

const prefix = '--aio-backend=';
const argument = process.argv.find(value => value.startsWith(prefix));
if (argument && process.isMainFrame && location.protocol === 'aio:' && location.host === 'desktop') {
  const listenForChat = (channel: 'chat:open' | 'chat:notice', callback: (pathname: string) => void) => {
    const listener = (_event: Electron.IpcRendererEvent, pathname: string) => callback(pathname);
    ipcRenderer.on(channel, listener);
    return () => { ipcRenderer.off(channel, listener); };
  };
  contextBridge.exposeInMainWorld('aioDesktop', {
    backendOrigin: argument.slice(prefix.length),
    saveBackendOrigin: (address: string) => ipcRenderer.invoke('server:save', address),
    notifyChatComplete: (pathname: string) => ipcRenderer.send('chat:completed', pathname),
    onOpenChat: (callback: (pathname: string) => void) => listenForChat('chat:open', callback),
    onChatNotice: (callback: (pathname: string) => void) => listenForChat('chat:notice', callback),
  });
}
