import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { MemoryRouter, Outlet, Route, Routes, useLocation } from 'react-router-dom';
import { App } from 'antd';
import { expect, it, vi } from 'vitest';
import { chatApi, portalApi, sessionsApi } from '@/lib/api';
import { cloudBrowserApi, type CloudBrowserSession } from '@/lib/api/cloudBrowser';
import { useChatStore } from '@/stores/chatStore';
import type { Session } from '@/lib/types';
import ChatPage from './ChatPage';
import AgentChatPage from './AgentChatPage';
import PortalChatPage from './portal/PortalChatPage';

vi.mock('@/hooks/useMobileChatViewport', () => ({ useMobileChatViewport: () => false }));
vi.mock('@/components/agent-config/useAgentDetails', () => ({
  useAgentDetails: (id?: string) => ({
    agent: id ? { id, name: '智能体', icon: 'robot', cloud_browser_enabled: true } : null,
    agentLoading: false,
    loadAgent: vi.fn(),
  }),
}));
vi.mock('@/components/chat/ChatHistorySidebar', () => ({ default: () => null }));
vi.mock('@/components/chat/SessionSidebar', () => ({ default: () => null }));
vi.mock('@/components/AgentConfigSidebar', () => ({ default: () => null }));
vi.mock('@/components/chat/SandboxFilePanel', () => ({ default: () => null }));
vi.mock('@/components/chat/WebpagePreviewPanel', () => ({ default: () => null }));
vi.mock('@/components/chat/ChatWindow', () => ({ default: () => null }));

const conversation: Session = {
  id: 'manual-chat', agent_id: 'a', title: '新对话', workspace_id: null,
  is_pinned: false, is_archived: false, source: 'chat', created_at: '', updated_at: '',
};
const browser: CloudBrowserSession = {
  id: 'manual-browser', chat_session_id: conversation.id, status: 'ready', standalone: true,
  control: 'human', control_epoch: 1, handoff_id: null, expires_at: null, continuation_run_id: null,
  requires_review: false, allowed_actions: ['control', 'stop'], reason: null, origins: ['*'],
};

function Shell() {
  return createElement('div', { 'data-pathname': useLocation().pathname },
    createElement(Outlet, { context: { navigation: null } }));
}

it.each([
  ['管理端会话', '/chat/:sessionId?', '/chat', ChatPage, false],
  ['智能体空聊', '/agents/:agentId/chat/:sessionId?', '/agents/a/chat', AgentChatPage, true],
  ['门户空聊', '/portal/agents/:agentId/chat/:sessionId?', '/portal/agents/a/chat', PortalChatPage, true],
] as const)('%s opens directly from the header', async (_title, path, base, Page, createOnOpen) => {
  (globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;
  const originalStore = useChatStore.getState();
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  const create = vi.fn(async () => {
    useChatStore.setState({ sessions: [conversation], activeSessionId: conversation.id });
    return conversation.id;
  });
  useChatStore.setState({
    activeSessionId: createOnOpen ? null : conversation.id,
    sessions: createOnOpen ? [] : [conversation],
    messages: {},
    loadSessions: vi.fn(),
    refreshSessions: vi.fn(),
    loadSessionMessages: vi.fn(),
    createSession: create,
  });
  vi.spyOn(portalApi, 'getAgent').mockResolvedValue({
    id: 'a', name: '智能体', description: '', icon: 'robot', welcome_message: null,
    starter_prompts: null, cloud_browser_enabled: true,
  });
  vi.spyOn(sessionsApi, 'getStatus').mockResolvedValue({ session_id: conversation.id, is_running: false, label: null, tool: null, source: null, started_at: null });
  vi.spyOn(chatApi, 'latestRun').mockResolvedValue(null);
  vi.spyOn(cloudBrowserApi, 'current').mockResolvedValue(null);
  const open = vi.spyOn(cloudBrowserApi, 'open').mockResolvedValue(browser);
  try {
    const known = createElement(Route, { path: path.slice(0, -1), element: createElement(Page) });
    const blank = createElement(Route, { path: path.replace('/:sessionId?', ''), element: createElement(Page) });
    const shell = createElement(Route, { element: createElement(Shell) }, blank, known);
    const route = createOnOpen ? base : `${base}/${conversation.id}`;
    const router = createElement(MemoryRouter, { initialEntries: [route] }, createElement(Routes, {}, shell));
    await act(async () => root.render(createElement(App, {}, router)));
    const toggle = () => container.querySelector<HTMLButtonElement>('[aria-controls="cloud-browser-sidebar"]')!;
    expect(toggle()?.getAttribute('aria-label')).toBe('打开云端浏览器');
    expect(open).not.toHaveBeenCalled();

    await act(async () => toggle().click());
    expect(toggle().getAttribute('aria-label')).toBe('收起云端浏览器');
    expect(open).toHaveBeenCalledExactlyOnceWith(conversation.id, expect.any(String), expect.any(AbortSignal));
    expect(create).toHaveBeenCalledTimes(createOnOpen ? 1 : 0);
    expect(container.querySelector('[data-pathname]')?.getAttribute('data-pathname')).toBe(`${base}/${conversation.id}`);
  } finally {
    await act(async () => root.unmount());
    container.remove();
    useChatStore.setState(originalStore);
    vi.restoreAllMocks();
  }
});
