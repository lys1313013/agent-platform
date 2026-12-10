import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { MemoryRouter, Outlet, Route, Routes } from 'react-router-dom';
import { App } from 'antd';
import { expect, it, vi } from 'vitest';
import { chatApi, commandsApi, portalApi, sessionsApi, workspacesApi } from '@/lib/api';
import { cloudBrowserApi } from '@/lib/api/cloudBrowser';
import { invalidateAuthSession } from '@/lib/authSession';
import type { Session } from '@/lib/types';
import { useChatStore } from '@/stores/chatStore';
import ChatPage from './ChatPage';
import AgentChatPage from './AgentChatPage';
import PortalChatPage from './portal/PortalChatPage';

vi.mock('@/hooks/useMobileChatViewport', () => ({ useMobileChatViewport: () => false }));
vi.mock('@/components/agent-config/useAgentDetails', () => ({
  useAgentDetails: () => ({ agent: { id: 'a', name: '智能体', icon: 'robot' }, agentLoading: false }),
}));
vi.mock('@/components/chat/ChatHistorySidebar', () => ({ default: () => null }));
vi.mock('@/components/chat/SessionSidebar', () => ({ default: () => null }));
vi.mock('@/components/AgentConfigSidebar', () => ({ default: () => null }));
vi.mock('@/components/chat/SandboxFilePanel', () => ({ default: () => null }));
vi.mock('@/components/chat/WebpagePreviewPanel', () => ({ default: () => null }));

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(complete => { resolve = complete; });
  return { promise, resolve };
}

function Shell() {
  return createElement(Outlet, { context: { navigation: null } });
}

it.each([
  ['普通聊天', '/chat', '/chat', ChatPage],
  ['智能体聊天', '/agents/:agentId/chat', '/agents/a/chat', AgentChatPage],
  ['门户聊天', '/portal/agents/:agentId/chat', '/portal/agents/a/chat', PortalChatPage],
] as const)('%s shows the first message through acceptance, reply and history reload', async (_name, path, url, Page) => {
  invalidateAuthSession();
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  const session: Session = {
    id: 'session-id', title: '对话', agent_id: Page === ChatPage ? null : 'a', workspace_id: null,
    is_pinned: false, is_archived: false, source: 'chat', created_at: '', updated_at: '',
  };
  const creation = deferred<Session>();
  const acceptance = deferred<boolean>();
  const retry = deferred<boolean>();
  let receive!: (event: Record<string, unknown>) => void;
  vi.spyOn(sessionsApi, 'create').mockReturnValue(creation.promise);
  vi.spyOn(sessionsApi, 'list').mockResolvedValue([]);
  vi.spyOn(sessionsApi, 'get').mockResolvedValue({ ...session, messages: [], has_more_messages: false });
  vi.spyOn(sessionsApi, 'getStatus').mockResolvedValue({
    session_id: session.id, is_running: false, label: null, tool: null, source: null, started_at: null,
  });
  vi.spyOn(workspacesApi, 'list').mockResolvedValue([]);
  vi.spyOn(commandsApi, 'list').mockResolvedValue([]);
  vi.spyOn(cloudBrowserApi, 'current').mockResolvedValue(null);
  vi.spyOn(portalApi, 'getAgent').mockResolvedValue({
    id: 'a', name: '智能体', icon: 'robot', description: '', welcome_message: null, starter_prompts: null,
  });
  vi.spyOn(chatApi, 'latestRun').mockResolvedValue(null);
  const stream = vi.spyOn(chatApi, 'stream')
    .mockImplementationOnce((_request, onEvent) => {
      receive = onEvent;
      return Object.assign(new AbortController(), { accepted: acceptance.promise });
    })
    .mockImplementationOnce((_request, onEvent) => {
      receive = onEvent;
      return Object.assign(new AbortController(), { accepted: retry.promise });
    });

  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  const editor = () => container.querySelector<HTMLTextAreaElement>('textarea[aria-label="对话消息"]')!;
  const rows = () => [...container.querySelectorAll('.chat-message-list [data-role]')];
  const userMessages = () => rows().filter(row => row.getAttribute('data-role') === 'user').map(row => row.textContent);
  const submit = () => act(async () => {
    editor().form!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  });
  const prompt = '发送第一条消息';

  try {
    const routes = createElement(Routes, null, createElement(Route, { element: createElement(Shell) },
      createElement(Route, { path, element: createElement(Page) }),
      createElement(Route, { path: `${path}/:sessionId`, element: createElement(Page) }),
    ));
    await act(async () => root.render(createElement(App, null,
      createElement(MemoryRouter, { initialEntries: [url] }, routes),
    )));
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(editor(), prompt);
      editor().dispatchEvent(new Event('input', { bubbles: true }));
    });

    await submit();
    expect(userMessages()).toEqual([`我${prompt}发送中`]);
    expect(editor().value).toBe('');
    expect(stream).not.toHaveBeenCalled();

    await act(async () => creation.resolve(session));
    expect(stream).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ session_id: session.id, message: prompt }), expect.any(Function), expect.any(String));
    expect(userMessages()).toEqual([`我${prompt}发送中`]);
    expect(editor().value).toBe('');

    await act(async () => {
      acceptance.resolve(false);
      receive({ type: 'error', message: '请求未受理' });
      receive({ type: 'closed' });
    });
    expect(userMessages()).toEqual([]);
    expect(editor().value).toBe(prompt);

    await submit();
    expect(stream).toHaveBeenCalledTimes(2);
    const userRow = rows()[0];
    await act(async () => retry.resolve(true));
    expect(userMessages()).toEqual([`我${prompt}`]);
    expect(rows()[0]).toBe(userRow);
    expect(editor().value).toBe('');

    const answer = '这是模型回复';
    await act(async () => receive({ type: 'done', message_id: 'server-reply', content: answer }));
    expect(rows().map(row => row.getAttribute('data-role'))).toEqual(['user', 'assistant']);
    expect(rows()[0]).toBe(userRow);
    expect(userMessages()).toEqual([`我${prompt}`]);
    expect(rows()[1].textContent).toContain(answer);

    vi.mocked(sessionsApi.get).mockResolvedValueOnce({
      ...session, has_more_messages: false,
      messages: [
        { id: 'server-message', role: 'user', content: prompt, created_at: '' },
        { id: 'server-reply', role: 'assistant', content: answer, created_at: '' },
      ],
    });
    await act(async () => useChatStore.getState().loadSessionMessages(session.id));
    expect(rows().map(row => row.getAttribute('data-role'))).toEqual(['user', 'assistant']);
    expect(userMessages()).toEqual([`我${prompt}`]);
  } finally {
    await act(async () => root.unmount());
    container.remove();
    vi.restoreAllMocks();
  }
});
