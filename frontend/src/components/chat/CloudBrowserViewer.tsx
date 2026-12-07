import { useEffect, useRef, useState } from 'react';
import { Button, Spin, theme } from 'antd';
import type RFB from '@novnc/novnc';
import { browserWebSocketUrl, cloudBrowserApi, type BrowserStreamRole } from '@/lib/api/cloudBrowser';
import { ApiError } from '@/lib/api/transport';
import { getAuthSignal } from '@/lib/authSession';
import './CloudBrowserViewer.css';

interface Props {
  sessionId: string;
  epoch: number;
  role: BrowserStreamRole;
  onDisconnect: () => void;
  reconnectable?: boolean;
}

const retryDelays = [750, 1500, 3000, 6000];
const stableConnectionMs = 30_000;

export default function CloudBrowserViewer({ sessionId, epoch, role, onDisconnect, reconnectable }: Props) {
  const { token } = theme.useToken();
  const screen = useRef<HTMLDivElement>(null);
  const clientRef = useRef<RFB>();
  const [attempt, setAttempt] = useState(0);
  const [status, setStatus] = useState<'connecting' | 'connected' | 'reconnecting' | 'disconnected' | 'unavailable'>('connecting');
  const disconnectRef = useRef(onDisconnect);
  disconnectRef.current = onDisconnect;
  const mobileKeyboard = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!screen.current) return;
    const target = screen.current;
    const authSignal = getAuthSignal();
    const lifetime = new AbortController();
    const canRetry = role === 'view' || reconnectable;
    let connection: AbortController | undefined;
    let connectTimeout: number | undefined;
    let retryTimer: number | undefined;
    let stableTimer: number | undefined;
    let failures = 0;

    function stopConnection() {
      connection?.abort();
      window.clearTimeout(connectTimeout);
      window.clearTimeout(stableTimer);
      clientRef.current?.disconnect();
      clientRef.current = undefined;
      target.replaceChildren();
    }

    function stop() {
      lifetime.abort();
      window.clearTimeout(retryTimer);
      stopConnection();
    }

    async function connect() {
      if (lifetime.signal.aborted || authSignal.aborted) return;
      connection = new AbortController();
      const { signal } = connection;
      setStatus(failures ? 'reconnecting' : 'connecting');

      function failed(terminal = false) {
        if (signal.aborted || lifetime.signal.aborted || authSignal.aborted) return;
        stopConnection();
        disconnectRef.current();
        if (terminal) {
          setStatus('unavailable');
          return;
        }
        const delay = canRetry ? retryDelays[failures] : undefined;
        if (delay === undefined) {
          setStatus('disconnected');
          return;
        }
        failures += 1;
        setStatus('reconnecting');
        retryTimer = window.setTimeout(() => void connect(), delay * (1 + Math.random() * 0.25));
      }

      connectTimeout = window.setTimeout(() => failed(), 15_000);
      try {
        const { default: Client } = await import('@novnc/novnc');
        signal.throwIfAborted();
        // Stream tickets are single-use and must match the current role and epoch.
        const { path } = await cloudBrowserApi.stream(sessionId, role, epoch, signal);
        signal.throwIfAborted();
        const client = new Client(target, browserWebSocketUrl(path), { wsProtocols: ['binary'] });
        clientRef.current = client;
        client.viewOnly = role !== 'control';
        client.showDotCursor = role === 'control';
        client.scaleViewport = true;
        client.resizeSession = false;
        client.background = 'transparent';
        client.addEventListener('connect', () => {
          if (signal.aborted) return;
          window.clearTimeout(connectTimeout);
          setStatus('connected');
          stableTimer = window.setTimeout(() => { failures = 0; }, stableConnectionMs);
          if (role === 'control') client.focus();
        });
        client.addEventListener('disconnect', () => failed());
        client.addEventListener('credentialsrequired', () => failed(true));
        client.addEventListener('securityfailure', () => failed(true));
      } catch (error) {
        const terminal = error instanceof ApiError && error.status >= 400 && error.status < 500
          && ![408, 425, 429].includes(error.status);
        failed(terminal);
      }
    }

    authSignal.addEventListener('abort', stop, { once: true });
    void connect();
    return () => {
      authSignal.removeEventListener('abort', stop);
      stop();
    };
  }, [attempt, epoch, reconnectable, role, sessionId]);

  // Keep the mobile keyboard input local to the viewer. Only key events go over RFB.
  const sendText = (target: HTMLInputElement) => {
    for (const character of target.value) {
      const code = character.codePointAt(0)!;
      clientRef.current?.sendKey(code > 0xff ? 0x01000000 + code : code, null);
    }
    target.value = '';
  };

  return (
    <div className="cloud-browser-screen relative min-h-0 flex-1 overflow-hidden"
      style={{ backgroundColor: token.colorBgLayout, color: token.colorTextSecondary }}>
      <div className="cloud-browser-screen-target absolute inset-0" data-testid="cloud-browser-screen"
        data-view-only={role === 'view' ? '' : undefined} ref={screen} />
      {(status === 'connecting' || status === 'reconnecting') && <div className="absolute inset-0 grid place-content-center gap-2 text-center" role="status">
        <Spin /><span>{status === 'reconnecting' ? '正在重连画面' : '正在连接画面'}</span>
      </div>}
      {status === 'unavailable' && <div className="absolute inset-0 grid place-content-center gap-2 text-center" role="status">
        <span>当前画面连接不可用</span>
      </div>}
      {status === 'disconnected' && <div className="absolute inset-0 grid place-content-center gap-2 text-center" role="status">
        <span>画面连接已断开</span>
        {(role === 'view' || reconnectable) && <Button size="small" onClick={() => setAttempt((value) => value + 1)}>重连画面</Button>}
      </div>}
      {status === 'connected' && role === 'control' && <div className="cloud-browser-touch-keyboard">
        <Button
          className="cloud-browser-touch-keyboard-button"
          aria-label="打开手机键盘"
          title="打开手机键盘"
          onClick={() => mobileKeyboard.current?.focus()}
        >
          <span aria-hidden="true">⌨︎</span>
        </Button>
        <input
          ref={mobileKeyboard}
          className="absolute bottom-0 left-0 h-px w-px opacity-0 pointer-events-none"
          aria-label="云端浏览器键盘"
          tabIndex={-1}
          autoComplete="off"
          autoCapitalize="off"
          spellCheck={false}
          onPaste={(event) => event.preventDefault()}
          onCompositionEnd={(event) => sendText(event.currentTarget)}
          onInput={(event) => {
            if (!(event.nativeEvent as InputEvent).isComposing) sendText(event.currentTarget);
          }}
          onKeyDown={(event) => {
            if (event.nativeEvent.isComposing) return;
            if (event.key === 'Backspace' || event.key === 'Enter' || event.key === 'Tab') {
              event.preventDefault();
              const keys = { Backspace: 0xff08, Enter: 0xff0d, Tab: 0xff09 };
              clientRef.current?.sendKey(keys[event.key], event.code || event.key);
            }
          }}
        />
      </div>}
    </div>
  );
}
