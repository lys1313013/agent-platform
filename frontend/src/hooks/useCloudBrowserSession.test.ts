import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { cloudBrowserApi, type CloudBrowserSession } from '@/lib/api/cloudBrowser';
import { ApiError } from '@/lib/api/transport';
import { chatApi } from '@/lib/api';
import { useChatStore } from '@/stores/chatStore';
import { useChatStream, type ChatStreamEvent } from './useChatStream';
import { useCloudBrowserSession } from './useCloudBrowserSession';

vi.mock('@/lib/api', () => ({
  chatApi: { latestRun: vi.fn(), watchRun: vi.fn() },
  sessionsApi: {}, workspacesApi: {},
}));

it('follows the server continuation exactly once without posting another user message', async () => {
  (globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;
  useChatStore.setState({ activeSessionId: 'chat', messages: {}, loadSessionMessages: vi.fn().mockResolvedValue(undefined) });
  const sourceRun = {
    id: 'source-run', session_id: 'chat', assistant_message_id: 'first-response',
    status: 'browser_handoff' as const, last_sequence: 2, stop_requested: false,
    can_resume: false, uncertain_tools: [],
  };
  vi.mocked(chatApi.latestRun).mockResolvedValue(sourceRun);
  let consume: ((event: ChatStreamEvent) => void) | undefined;
  vi.mocked(chatApi.watchRun).mockImplementation((_id, onEvent) => {
    consume = onEvent;
    return new AbortController();
  });
  const handoff: CloudBrowserSession = {
    id: 'browser', chat_session_id: 'chat', status: 'ready', control: 'human',
    control_epoch: 3, handoff_id: 'handoff', expires_at: null, continuation_run_id: null,
    requires_review: false, allowed_actions: ['control', 'return'], reason: 'login', origins: [],
  };
  const next: CloudBrowserSession = {
    ...handoff, control: 'agent', control_epoch: 5, continuation_run_id: 'continuation-run',
  };
  const get = vi.spyOn(cloudBrowserApi, 'current').mockResolvedValue(handoff);
  const root = createRoot(document.createElement('div'));
  let chat!: ReturnType<typeof useChatStream>;
  function Harness() {
    chat = useChatStream({ cloudBrowser: true });
    return null;
  }

  try {
    await act(async () => root.render(createElement(Harness)));
    expect(chat.cloudBrowser.session).toEqual(handoff);
    expect(chatApi.watchRun).not.toHaveBeenCalled();
    await act(async () => chat.cloudBrowser.adopt(next));
    expect(chatApi.watchRun).toHaveBeenCalledExactlyOnceWith('continuation-run', expect.any(Function));
    expect(chat.streaming.isStreaming).toBe(true);

    get.mockResolvedValue(next);
    await act(async () => consume?.({ type: 'browser_session', sequence: 1 }));
    expect(get).toHaveBeenCalledTimes(2);
    expect(chatApi.watchRun).toHaveBeenCalledOnce();

    await act(async () => consume?.({ type: 'done', sequence: 2, message_id: 'continuation-message', content: '已接续操作' }));
    expect(useChatStore.getState().messages.chat).toEqual([
      expect.objectContaining({ id: 'continuation-message', role: 'assistant', content: '已接续操作' }),
    ]);
  } finally {
    await act(async () => root.unmount());
    vi.restoreAllMocks();
  }
});

it('refreshes a preview without following its completed continuation or adopting an old close response', async () => {
  (globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;
  const preview: CloudBrowserSession = {
    id: 'preview', chat_session_id: 'chat', status: 'preview', control: 'agent',
    control_epoch: 5, handoff_id: null, expires_at: null, continuation_run_id: 'finished-run',
    requires_review: false, allowed_actions: ['view', 'stop'], reason: 'run_finished', origins: [],
  };
  const reserved: CloudBrowserSession = {
    ...preview, id: 'new-browser', status: 'reserved', continuation_run_id: null, allowed_actions: [],
  };
  const onContinuation = vi.fn();
  const current = vi.spyOn(cloudBrowserApi, 'current').mockResolvedValue(preview);
  const root = createRoot(document.createElement('div'));
  let browser!: ReturnType<typeof useCloudBrowserSession>;
  function Harness() {
    browser = useCloudBrowserSession('chat', 0, onContinuation, 'identity');
    return null;
  }
  vi.useFakeTimers();
  try {
    await act(async () => root.render(createElement(Harness)));
    expect(browser.session).toEqual(preview);
    expect(onContinuation).not.toHaveBeenCalled();
    const oldAdopt = browser.adopt;

    current.mockResolvedValue(reserved);
    await act(async () => { await vi.advanceTimersByTimeAsync(2400); });
    expect(browser.session).toEqual(reserved);
    await act(async () => oldAdopt({ ...preview, status: 'closed', allowed_actions: [] }));
    expect(browser.session).toEqual(reserved);

    current.mockResolvedValue(preview);
    await act(async () => browser.refresh());
    current.mockRejectedValue(new ApiError(403, '无权访问'));
    await act(async () => browser.refresh());
    expect(browser.session).toBeNull();
  } finally {
    await act(async () => root.unmount());
    vi.useRealTimers();
    vi.restoreAllMocks();
  }
});

it('creates a conversation before opening a manual browser and keeps the same session when toggled', async () => {
  (globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;
  const manual: CloudBrowserSession = {
    id: 'manual', chat_session_id: 'new-chat', status: 'ready', control: 'human', standalone: true,
    control_epoch: 1, handoff_id: null, expires_at: null, continuation_run_id: null,
    requires_review: false, allowed_actions: ['control', 'stop'], reason: null, origins: ['*'],
  };
  const root = createRoot(document.createElement('div'));
  let browser!: ReturnType<typeof useCloudBrowserSession>;
  function Harness({ chatId }: { chatId: string | null }) {
    browser = useCloudBrowserSession(chatId, 0, vi.fn(), 'account', ensure);
    return null;
  }
  const ensure = vi.fn(async () => {
    root.render(createElement(Harness, { chatId: 'new-chat' }));
    return 'new-chat';
  });
  let resolveOpen!: (session: CloudBrowserSession) => void;
  const current = vi.spyOn(cloudBrowserApi, 'current').mockResolvedValue(null);
  const open = vi.spyOn(cloudBrowserApi, 'open').mockImplementation(
    () => new Promise((resolve) => { resolveOpen = resolve; }),
  );

  try {
    await act(async () => root.render(createElement(Harness, { chatId: null })));
    expect(browser.open).toBe(false);
    await act(async () => browser.toggle());
    expect(browser.open).toBe(true);
    expect(browser.starting).toBe(true);
    expect(ensure).toHaveBeenCalledOnce();
    expect(open).toHaveBeenCalledExactlyOnceWith('new-chat', expect.any(String), expect.any(AbortSignal));

    current.mockResolvedValue(manual);
    await act(async () => resolveOpen(manual));
    expect(browser.session).toEqual(manual);
    expect(browser.starting).toBe(false);
    await act(async () => browser.toggle());
    expect(browser.open).toBe(false);
    expect(browser.session).toEqual(manual);
    await act(async () => browser.toggle());
    expect(browser.open).toBe(true);
    expect(open).toHaveBeenCalledOnce();
  } finally {
    await act(async () => root.unmount());
    vi.restoreAllMocks();
  }
});

it('keeps panel visibility and opening failures with their own conversation', async () => {
  (globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;
  const other: CloudBrowserSession = {
    id: 'other-browser', chat_session_id: 'other-chat', status: 'preview', control: 'agent',
    control_epoch: 1, handoff_id: null, expires_at: null, continuation_run_id: null,
    requires_review: false, allowed_actions: ['view', 'stop'], reason: null, origins: ['*'],
  };
  const root = createRoot(document.createElement('div'));
  let browser!: ReturnType<typeof useCloudBrowserSession>;
  function Harness({ chatId }: { chatId: string | null }) {
    browser = useCloudBrowserSession(chatId, 0, vi.fn(), 'account');
    return null;
  }
  const select = (chatId: string | null) => act(async () => root.render(createElement(Harness, { chatId })));
  let rejectOpen!: (error: Error) => void;
  vi.spyOn(cloudBrowserApi, 'current').mockImplementation(async (id) => id === other.chat_session_id ? other : null);
  const open = vi.spyOn(cloudBrowserApi, 'open').mockImplementation(
    () => new Promise((_, reject) => { rejectOpen = reject; }),
  );

  try {
    await select('first-chat');
    await act(async () => browser.toggle());
    expect(browser.open).toBe(true);
    expect(browser.starting).toBe(true);
    await act(async () => browser.toggle());
    expect(browser.open).toBe(false);

    await select('other-chat');
    expect(browser.open).toBe(true);
    expect(browser.starting).toBe(false);
    expect(browser.session).toEqual(other);
    await act(async () => rejectOpen(new Error('原聊天无法打开浏览器')));
    expect(browser.openError).toBeUndefined();
    expect(browser.open).toBe(true);

    await select('first-chat');
    expect(browser.open).toBe(false);
    expect(browser.openError).toBe('原聊天无法打开浏览器');
    await act(async () => browser.toggle());
    expect(open).toHaveBeenCalledTimes(2);
    expect(browser.open).toBe(true);

    await select(null);
    expect(browser.open).toBe(false);
    expect(browser.starting).toBe(false);
    expect(browser.openError).toBeUndefined();
    await select('new-chat');
    expect(browser.open).toBe(false);
    expect(browser.starting).toBe(false);
  } finally {
    await act(async () => root.unmount());
    vi.restoreAllMocks();
  }
});
