declare global {
  interface Window {
    agentDesktopSettings?: {
      readonly backendOrigin: string;
      saveBackendOrigin: (address: string) => Promise<string | null>;
    };
    agentDesktop?: {
      notifyChatComplete: (pathname: string) => void;
      onOpenChat: (navigate: (pathname: string) => void) => () => void;
      onChatNotice: (callback: (pathname: string) => void) => () => void;
    };
    /** @deprecated Older desktop clients load the current web application. */
    aioDesktop?: Window['agentDesktop'];
  }
}

export function getDesktopBridge() {
  return window.agentDesktop ?? window.aioDesktop;
}
