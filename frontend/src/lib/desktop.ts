declare global {
  interface Window {
    aioDesktopSettings?: {
      readonly backendOrigin: string;
      saveBackendOrigin: (address: string) => Promise<string | null>;
    };
    aioDesktop?: {
      notifyChatComplete: (pathname: string) => void;
      onOpenChat: (navigate: (pathname: string) => void) => () => void;
      onChatNotice: (callback: (pathname: string) => void) => () => void;
    };
  }
}

export {};
