import { useCallback, useEffect, useRef, useState } from 'react';
import { cloudBrowserApi, type CloudBrowserSession } from '@/lib/api/cloudBrowser';
import { ApiError } from '@/lib/api/transport';

export function isCloudBrowserActive(session: CloudBrowserSession | null) {
  return !!session && session.status !== 'closed' && session.status !== 'failed';
}

export function useCloudBrowserSession(chatId: string | null, revision: number, onContinuation: (chatId: string, runId: string) => void, identity: string, ensureChat?: () => Promise<string | null>) {
  const panelKey = JSON.stringify([identity, chatId]);
  const [panels, setPanels] = useState<Record<string, boolean>>({});
  const [snapshot, setSnapshot] = useState<{ identity: string; chatId: string; value: CloudBrowserSession | null }>();
  const [openingState, setOpeningState] = useState<{ identity: string; chatId: string | null; error?: string }>();
  const starting = openingState?.identity === identity && !openingState.error
    && openingState.chatId === chatId;
  const openError = openingState?.identity === identity && openingState.chatId === chatId
    ? openingState.error : undefined;
  const openRequest = useRef<{ controller: AbortController; chatId: string | null }>();
  const requestKey = useRef<{ chatId: string; id: string }>();
  useEffect(() => () => {
    openRequest.current?.controller.abort();
    openRequest.current = undefined;
    requestKey.current = undefined;
  }, [identity]);
  const lastState = snapshot?.identity === identity ? snapshot.value : null;
  const [failedRead, setFailedRead] = useState<{ chatId: string; identity: string }>();
  const session = lastState?.chat_session_id === chatId ? lastState : null;
  const open = panels[panelKey] ?? isCloudBrowserActive(session);
  const readError = failedRead?.chatId === chatId && failedRead?.identity === identity
    ? '无法读取云端浏览器状态' : null;
  const loading = !!chatId && !readError && (snapshot?.identity !== identity || snapshot.chatId !== chatId);
  const latestRead = useRef<AbortController>();
  const watchedRun = useRef<string>();
  const currentSession = useRef({ chatId, identity, session });
  currentSession.current = { chatId, identity, session };
  const continuationRef = useRef(onContinuation);
  continuationRef.current = onContinuation;

  const refresh = useCallback(async () => {
    if (!chatId || currentSession.current.chatId !== chatId || currentSession.current.identity !== identity) return;
    latestRead.current?.abort();
    const request = new AbortController();
    latestRead.current = request;
    try {
      const state = await cloudBrowserApi.current(chatId, request.signal);
      if (!request.signal.aborted) {
        setSnapshot((previous) => {
          const old = previous?.identity === identity ? previous.value : null;
          const value = state ?? (old?.chat_session_id === chatId && !isCloudBrowserActive(old) ? old : null);
          return { identity, chatId, value };
        });
        setFailedRead(undefined);
      }
    } catch (error) {
      if (request.signal.aborted) return;
      if (error instanceof ApiError && [403, 404].includes(error.status)) {
        setSnapshot({ identity, chatId, value: null });
        setFailedRead(undefined);
        return;
      }
      setFailedRead({ chatId, identity });
    } finally {
      if (latestRead.current === request) latestRead.current = undefined;
    }
  }, [chatId, identity]);

  useEffect(() => {
    void refresh();
    return () => latestRead.current?.abort();
  }, [refresh, revision]);

  async function start() {
    if (openRequest.current?.chatId === chatId) return;
    openRequest.current?.controller.abort();
    const controller = new AbortController();
    const { signal } = controller;
    const attempt = { controller, chatId };
    openRequest.current = attempt;
    let target = chatId;
    setOpeningState({ identity, chatId: target });
    try {
      target ??= await ensureChat?.() ?? null;
      signal.throwIfAborted();
      if (!target) throw new Error('请先创建智能体会话');
      attempt.chatId = target;
      if (!chatId) {
        const targetKey = JSON.stringify([identity, target]);
        setPanels(({ [panelKey]: openingPreference, ...previous }) => ({
          ...previous, [targetKey]: openingPreference ?? true,
        }));
      }
      setOpeningState({ identity, chatId: target });
      if (requestKey.current?.chatId !== target) requestKey.current = { chatId: target, id: crypto.randomUUID() };
      const state = await cloudBrowserApi.open(target, requestKey.current.id, signal);
      signal.throwIfAborted();
      requestKey.current = undefined;
      if (currentSession.current.identity === identity
        && (currentSession.current.chatId === target || (!chatId && !currentSession.current.chatId))) {
        latestRead.current?.abort();
        setSnapshot({ identity, chatId: target, value: state });
        setFailedRead(undefined);
      }
      setOpeningState(undefined);
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof ApiError && error.status === 409) void refresh();
      setOpeningState({
        identity, chatId: target,
        error: error instanceof Error ? error.message : '云端浏览器启动失败，请重试。',
      });
    } finally {
      if (openRequest.current === attempt) openRequest.current = undefined;
    }
  }

  function toggle() {
    setPanels((previous) => ({ ...previous, [panelKey]: !open }));
    const expired = session?.expires_at && Date.parse(session.expires_at) <= Date.now();
    if (!open && (!isCloudBrowserActive(session) || session?.status === 'preview' || expired)) void start();
  }

  const active = isCloudBrowserActive(session);
  useEffect(() => {
    if (!chatId) return;
    const reconnect = () => {
      if (document.visibilityState !== 'hidden') void refresh();
    };
    const timer = active ? window.setInterval(() => { if (!latestRead.current) reconnect(); }, 2400) : undefined;
    window.addEventListener('online', reconnect);
    document.addEventListener('visibilitychange', reconnect);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener('online', reconnect);
      document.removeEventListener('visibilitychange', reconnect);
    };
  }, [active, chatId, refresh]);

  const adopt = useCallback((state: CloudBrowserSession) => {
    const current = currentSession.current;
    if (current.identity !== identity || current.chatId !== chatId
      || state.chat_session_id !== chatId || current.session?.id !== state.id
      || state.control_epoch < current.session.control_epoch) return;
    if (current.session.status === 'preview' && !['preview', 'closing', 'closed', 'failed'].includes(state.status)) return;
    latestRead.current?.abort();
    setSnapshot((previous) => {
      const old = previous?.value;
      if (previous?.identity !== identity || old?.id !== state.id || state.control_epoch < old.control_epoch
        || (old.status === 'preview' && !['preview', 'closing', 'closed', 'failed'].includes(state.status))) return previous;
      return { identity, chatId, value: state };
    });
    setFailedRead(undefined);
  }, [chatId, identity]);

  const continuation = session?.status === 'ready' ? session.continuation_run_id : null;
  useEffect(() => {
    if (chatId && active && continuation && continuation !== watchedRun.current) {
      watchedRun.current = continuation;
      continuationRef.current(chatId, continuation);
    }
  }, [active, chatId, continuation]);

  return { session, loading, readError, refresh, adopt, open, toggle, starting, openError, start };
}
