import { act, createElement, type ComponentType } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { App } from 'antd';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { Agent } from '@/lib/types';
import { useAuthStore } from '@/stores/authStore';
import { adminApi, systemConfigApi, agentsApi, channelBindingsApi, channelsApi, toolsApi, usersApi, cronJobsApi, graphKnowledgeApi, knowledgeApi, mcpApi, modelsApi, ragflowSettingsApi, remoteToolsApi } from '@/lib/api';
import SystemConfigPage from './SystemConfigPage';
import ChannelsPage from './ChannelsPage';
import CronJobsPage from './CronJobsPage';
import KnowledgeGraphPage from './KnowledgeGraphPage';
import KnowledgeManagementPage from './KnowledgeManagementPage';
import McpManagementPage from './McpManagementPage';
import RemoteToolManagementPage from './RemoteToolManagementPage';

let root: Root;
let container: HTMLDivElement;
const original = useAuthStore.getState();

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  useAuthStore.setState({ role: 'user', tenantRole: null, permissions: [] });
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  vi.spyOn(cronJobsApi, 'list').mockResolvedValue({ items: [], total: 0 });
  vi.spyOn(agentsApi, 'adminList').mockResolvedValue([]);
  vi.spyOn(agentsApi, 'list').mockResolvedValue([]);
  vi.spyOn(toolsApi, 'list').mockResolvedValue([]);
  vi.spyOn(usersApi, 'list').mockResolvedValue([]);
  vi.spyOn(channelBindingsApi, 'list').mockResolvedValue([]);
  vi.spyOn(channelsApi, 'available').mockResolvedValue([]);
  vi.spyOn(channelsApi, 'list').mockResolvedValue([]);
  vi.spyOn(modelsApi, 'list').mockResolvedValue([]);
  vi.spyOn(graphKnowledgeApi, 'list').mockResolvedValue([]);
  vi.spyOn(knowledgeApi, 'list').mockResolvedValue([]);
  vi.spyOn(ragflowSettingsApi, 'get').mockResolvedValue({ base_url: '', has_api_key: false });
  vi.spyOn(mcpApi, 'list').mockResolvedValue([]);
  vi.spyOn(remoteToolsApi, 'list').mockResolvedValue([]);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  useAuthStore.setState(original);
  vi.restoreAllMocks();
});

const pages: [string, ComponentType, { list: (...args: never[]) => unknown }][] = [
  ['channel management', ChannelsPage, channelsApi],
  ['cron jobs', CronJobsPage, cronJobsApi],
  ['knowledge graph', KnowledgeGraphPage, graphKnowledgeApi],
  ['knowledge management', KnowledgeManagementPage, knowledgeApi],
  ['MCP management', McpManagementPage, mcpApi],
  ['remote tools', RemoteToolManagementPage, remoteToolsApi],
];

it.each(pages)('%s keeps hook order stable across role changes and fetches only for active members', async (_name, Page, api) => {
  await act(async () => root.render(createElement(MemoryRouter, null,
    createElement(App, null, createElement(Page)),
  )));
  expect(api.list).not.toHaveBeenCalled();
  expect(ragflowSettingsApi.get).not.toHaveBeenCalled();
  expect(agentsApi.adminList).not.toHaveBeenCalled();
  expect(channelsApi.list).not.toHaveBeenCalled();

  // Rendering the content is allowed to mount/unmount, without changing the guard's hook order.
  await act(async () => useAuthStore.setState({ role: 'user', tenantRole: 'member', permissions: ['resources.own'] }));
  expect(usersApi.list).not.toHaveBeenCalled();
  expect(api.list).toHaveBeenCalledTimes(1);
  await act(async () => useAuthStore.setState({ role: 'superadmin', tenantRole: null, permissions: ['platform.manage'] }));
  expect(api.list).toHaveBeenCalledTimes(1);
  await act(async () => useAuthStore.setState({ role: 'user', tenantRole: 'admin', permissions: ['resources.own', 'resources.manage'] }));
  expect(api.list).toHaveBeenCalledTimes(2);
});

it('shows a retry instead of an empty channel list when loading fails', async () => {
  useAuthStore.setState({ role: 'user', tenantRole: 'member', permissions: ['resources.own'] });
  vi.mocked(channelsApi.list).mockRejectedValueOnce(new Error('渠道服务暂时不可用'));
  await act(async () => root.render(createElement(MemoryRouter, null,
    createElement(App, null, createElement(ChannelsPage)),
  )));
  expect(container.textContent).toContain('渠道加载失败');
  expect(container.textContent).not.toContain('添加机器人并绑定本人账号');
  const retry = Array.from(container.querySelectorAll('button')).find(button => button.textContent === '重新加载');
  expect(retry).toBeDefined();
  await act(async () => retry?.click());
  expect(channelsApi.list).toHaveBeenCalledTimes(2);
  expect(usersApi.list).not.toHaveBeenCalled();
  expect(container.textContent).not.toContain('渠道加载失败');
  expect(container.textContent).toContain('添加机器人并绑定本人账号');
});

it('selects the requested agent even when the channel form opens before the agent list arrives', async () => {
  useAuthStore.setState({ role: 'user', tenantRole: 'member', permissions: ['resources.own'] });
  let resolveAgents!: (agents: Agent[]) => void;
  vi.mocked(agentsApi.list).mockReturnValueOnce(new Promise<Agent[]>(resolve => { resolveAgents = resolve; }));
  await act(async () => root.render(createElement(MemoryRouter, { initialEntries: ['/channels?agent=my-agent'] },
    createElement(App, null, createElement(ChannelsPage)),
  )));
  const add = Array.from(container.querySelectorAll('button')).find(button => button.textContent?.includes('添加渠道'));
  await act(async () => add?.click());
  const dialog = document.querySelector('[role="dialog"]');
  expect(dialog?.textContent).toContain('正在加载智能体');
  await act(async () => resolveAgents([
    { id: 'my-agent', name: '张三的助手', is_active: true, can_edit: true } as Agent,
  ]));
  expect(dialog?.textContent).toContain('张三的助手');
  expect(usersApi.list).not.toHaveBeenCalled();
});

it('loads only platform settings for a super administrator with no business membership', async () => {
  const title = vi.spyOn(systemConfigApi, 'getAutoTitle').mockResolvedValue({
    model_id: null, prompt: 'Prompt', default_prompt: 'Prompt',
  });
  const tenantModels = vi.spyOn(adminApi, 'listModels').mockResolvedValue([]);
  useAuthStore.setState({ role: 'superadmin', tenantRole: null, permissions: ['platform.manage'] });
  await act(async () => root.render(createElement(MemoryRouter, null,
    createElement(App, null, createElement(SystemConfigPage)),
  )));
  expect(title).toHaveBeenCalledTimes(1);
  expect(ragflowSettingsApi.get).toHaveBeenCalledTimes(1);
  expect(tenantModels).not.toHaveBeenCalled();
  expect(knowledgeApi.list).not.toHaveBeenCalled();
  expect(container.textContent).toContain('RAGFlow 全局配置');
  await act(async () => useAuthStore.setState({ role: 'user', tenantRole: 'admin', permissions: ['models.manage'] }));
  expect(container.textContent).not.toContain('RAGFlow 全局配置');
});
