declare global {
  interface Window {
    aioDesktop?: {
      readonly backendOrigin: string;
      saveBackendOrigin: (address: string) => Promise<string | null>;
      notifyChatComplete: (pathname: string) => void;
      onOpenChat: (navigate: (pathname: string) => void) => () => void;
      onChatNotice: (callback: (pathname: string) => void) => () => void;
    };
  }
}

export const desktopBackendOrigin = window.location.protocol === 'aio:' ? window.aioDesktop?.backendOrigin : undefined;
export const apiBase = (desktopBackendOrigin ?? '') + '/api';
