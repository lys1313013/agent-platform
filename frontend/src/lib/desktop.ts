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
  }
}

export {};
