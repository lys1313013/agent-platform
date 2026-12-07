import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cloudBrowserApi, type CloudBrowserSession } from '@/lib/api/cloudBrowser';
import CloudBrowserPanel from './CloudBrowserPanel';

vi.mock('./CloudBrowserViewer', () => ({
  default: ({ role }: { role: string }) => createElement('div', { 'data-role': role }),
}));

const observed: CloudBrowserSession = {
  id: 'browser', chat_session_id: 'chat', status: 'ready', control: 'agent',
  control_epoch: 1, handoff_id: null, expires_at: null, continuation_run_id: null,
  requires_review: false, allowed_actions: ['view', 'takeover', 'stop'], reason: null, origins: [],
};
const human: CloudBrowserSession = {
  ...observed, control: 'human', control_epoch: 3, handoff_id: 'handoff',
  allowed_actions: ['takeover', 'control', 'return', 'stop'],
};
let root: Root;
let target: HTMLElement;

beforeEach(() => {
  (globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;
  target = document.createElement('div');
  document.body.append(target);
  root = createRoot(target);
});

afterEach(async () => {
  await act(async () => root.unmount());
  target.remove();
  vi.restoreAllMocks();
});

async function click(label: string, scope: ParentNode = target) {
  const button = [...scope.querySelectorAll('button')].find((node) =>
    node.textContent === label || node.getAttribute('aria-label') === label);
  expect(button).toBeDefined();
  await act(async () => button!.click());
}

describe('cloud browser viewer permissions', () => {
  it('requests write only after this client takes over and drops it on return', async () => {
    const takeover = vi.spyOn(cloudBrowserApi, 'takeover').mockResolvedValue(human);
    const resumed: CloudBrowserSession = {
      ...observed, control_epoch: 5, continuation_run_id: 'run-2',
    };
    const returnToAgent = vi.spyOn(cloudBrowserApi, 'returnToAgent').mockResolvedValue(resumed);
    const refresh = vi.fn().mockResolvedValue(undefined);
    const adopt = vi.fn((session: CloudBrowserSession) => render(session));
    function render(session: CloudBrowserSession) {
      root.render(createElement(CloudBrowserPanel, { session, readError: null, refresh, adopt }));
    }

    await act(async () => render(observed));
    expect(target.querySelector('[data-role="view"]')).toBeTruthy();
    expect(target.textContent).not.toContain('交还给 Agent');
    await click('控制浏览器');
    expect(takeover).toHaveBeenCalledWith(observed, expect.any(String), expect.any(AbortSignal));
    expect(target.querySelector('[data-role="control"]')).toBeTruthy();

    expect(target.textContent).not.toContain('控制浏览器');
    await click('交还给 Agent');
    expect(returnToAgent).toHaveBeenCalledWith(human, expect.any(String), false, expect.any(AbortSignal));
    expect(adopt).toHaveBeenLastCalledWith(resumed);
    expect(target.querySelector('[data-role="control"]')).toBeNull();
    expect(target.querySelector('[data-role="view"]')).toBeTruthy();
  });

  it('places secondary actions in More and asks before stopping', async () => {
    const stop = vi.spyOn(cloudBrowserApi, 'stop').mockResolvedValue({ ...human, status: 'closed' });
    const session: CloudBrowserSession = {
      ...human, reason: 'login', expires_at: '2030-01-01T09:00:00Z',
      origins: ['https://restricted.example.test'],
      allowed_actions: [...human.allowed_actions, 'origins'],
    };
    await act(async () => root.render(createElement(CloudBrowserPanel, {
      session, readError: null, refresh: vi.fn(), adopt: vi.fn(),
    })));

    const toolbar = target.querySelector('[aria-label="云端浏览器工具"]')!;
    expect(toolbar.textContent).toContain('控制浏览器');
    expect(toolbar.textContent).not.toMatch(/交还给 Agent|停止浏览器|补充网站来源|接管截止/);
    await click('更多操作');
    const menu = document.querySelector('[role="menu"]')!;
    expect(menu.textContent).toMatch(/请在网页中登录.*接管截止/);
    expect(menu.textContent).toContain('交还给 Agent');
    expect(menu.textContent).toContain('补充网站来源');
    const stopItem = [...menu.querySelectorAll<HTMLElement>('[role="menuitem"]')]
      .find((item) => item.textContent === '停止浏览器');
    expect(stopItem).toBeDefined();
    await act(async () => stopItem!.click());

    const dialog = document.querySelector('[role="dialog"]')!;
    expect(dialog.textContent).toContain('停止云端浏览器？');
    expect(stop).not.toHaveBeenCalled();
    await click('停止浏览器', dialog);
    expect(stop).toHaveBeenCalledExactlyOnceWith('browser', expect.any(AbortSignal));
  });

  it('omits origin changes for public sessions even when an older server offers them', async () => {
    const session: CloudBrowserSession = {
      ...observed, origins: ['*'], allowed_actions: [...observed.allowed_actions, 'origins'],
    };
    await act(async () => root.render(createElement(CloudBrowserPanel, {
      session, readError: null, refresh: vi.fn(), adopt: vi.fn(),
    })));
    await click('更多操作');
    const menu = document.querySelector('[role="menu"]')!;
    expect(menu.textContent).toContain('停止浏览器');
    expect(menu.textContent).not.toContain('补充网站来源');
  });

  it('requires review on return without keeping a checkbox above the canvas', async () => {
    const review = { ...human, requires_review: true };
    const takeover = vi.spyOn(cloudBrowserApi, 'takeover').mockResolvedValue(review);
    const returnToAgent = vi.spyOn(cloudBrowserApi, 'returnToAgent').mockResolvedValue(observed);
    const adopt = (session: CloudBrowserSession) => root.render(createElement(CloudBrowserPanel, {
      session, readError: null, refresh: vi.fn(), adopt,
    }));

    await act(async () => adopt(observed));
    await click('控制浏览器');
    expect(takeover).toHaveBeenCalledOnce();
    expect(target.querySelector('input[type="checkbox"]')).toBeNull();
    await click('交还给 Agent');

    const dialog = document.querySelector('[role="dialog"]')!;
    const checkbox = dialog.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
    expect(checkbox).toBeTruthy();
    await click('交还给 Agent', dialog);
    expect(returnToAgent).not.toHaveBeenCalled();
    await act(async () => checkbox.click());
    await click('交还给 Agent', dialog);
    expect(returnToAgent).toHaveBeenCalledExactlyOnceWith(review, expect.any(String), true, expect.any(AbortSignal));
  });

  it('reports when an ended saved identity session could not save this login state', async () => {
    const closed = { ...observed, status: 'closed' as const, allowed_actions: [] };
    const render = (session: CloudBrowserSession) => root.render(createElement(CloudBrowserPanel, {
      session, readError: null, refresh: vi.fn(), adopt: vi.fn(),
    }));

    await act(async () => render({ ...closed, profile_snapshot_status: 'not_saved' }));
    expect(target.textContent).toContain('本次登录状态未保存。');

    await act(async () => render({ ...closed, profile_snapshot_status: null }));
    expect(target.textContent).not.toContain('登录状态');
  });

  it('keeps the completed page visible and releases it when the preview is closed', async () => {
    const preview: CloudBrowserSession = { ...observed, status: 'preview', allowed_actions: ['view', 'stop'] };
    const closed: CloudBrowserSession = { ...preview, status: 'closed', allowed_actions: [] };
    let complete!: (state: CloudBrowserSession) => void;
    const stop = vi.spyOn(cloudBrowserApi, 'stop')
      .mockRejectedValueOnce(new Error('关闭失败'))
      .mockImplementationOnce(() => new Promise((resolve) => { complete = resolve; }));
    const refresh = vi.fn().mockResolvedValue(undefined);
    const adopt = (session: CloudBrowserSession) => root.render(createElement(CloudBrowserPanel, {
      session, readError: null, refresh, adopt,
    }));

    await act(async () => adopt(observed));
    const viewer = target.querySelector('[data-role="view"]');
    await act(async () => adopt(preview));
    expect(viewer).toBeTruthy();
    expect(target.querySelector('[data-role="view"]')).toBe(viewer);
    expect(target.querySelector('[aria-label="云端浏览器工具"] [role="status"]')?.textContent).toBe('任务已完成 · 只读');
    expect(target.textContent).not.toContain('控制浏览器');

    await click('关闭预览');
    expect(target.textContent).toContain('关闭失败');
    expect(target.querySelector('[data-role="view"]')).toBe(viewer);
    await click('关闭预览');
    expect(stop).toHaveBeenLastCalledWith('browser', expect.any(AbortSignal));
    expect(target.querySelector('button.ant-btn-loading')).toBeTruthy();
    await act(async () => complete(closed));
    expect(target.querySelector('[data-role="view"]')).toBeNull();
    expect(refresh).toHaveBeenCalledTimes(2);
  });

  it('hides stale preview pixels when the server deadline passes', async () => {
    const preview: CloudBrowserSession = {
      ...observed,
      status: 'preview',
      allowed_actions: ['view', 'stop'],
      expires_at: new Date(Date.now() + 1000).toISOString(),
    };
    const refresh = vi.fn().mockResolvedValue(undefined);
    vi.useFakeTimers();
    try {
      await act(async () => root.render(createElement(CloudBrowserPanel, {
        session: preview, readError: null, refresh, adopt: vi.fn(),
      })));
      expect(target.querySelector('[data-role="view"]')).toBeTruthy();
      await act(async () => vi.advanceTimersByTime(1000));
      expect(target.querySelector('[data-role="view"]')).toBeNull();
      expect(target.textContent).toContain('会话已到期');
      expect(refresh).toHaveBeenCalledOnce();
    } finally {
      vi.useRealTimers();
    }
  });

  it('displays only a reported origin during agent viewing', async () => {
    const render = (session: CloudBrowserSession) => root.render(createElement(CloudBrowserPanel, {
      session, readError: null, refresh: vi.fn(), adopt: vi.fn(),
    }));

    await act(async () => render({ ...observed, origins: ['https://approved.example.test'] }));
    await click('更多操作');
    const menuText = () => document.querySelector('[role="menu"]')?.textContent;
    expect(menuText()).not.toContain('approved.example.test');

    await act(async () => render({ ...observed, origin: 'https://current.example.test' }));
    expect(target.querySelector('[role="status"]')?.textContent).toBe('Agent 正在操作 · 只读');
    expect(target.textContent).not.toContain('current.example.test');
    expect(menuText()).toContain('当前站点 https://current.example.test');

    await act(async () => render({ ...observed, origin: 'https://current.example.test?private=value' }));
    expect(menuText()).not.toContain('current.example.test');

    await act(async () => render({ ...human, origin: 'https://current.example.test', reason: 'verification' }));
    expect(menuText()).not.toContain('current.example.test');
    expect(target.textContent).toContain('请在网页中完成验证');
  });

  it('never opens write from a human status discovered on reload', async () => {
    const refresh = vi.fn().mockResolvedValue(undefined);
    await act(async () => root.render(createElement(CloudBrowserPanel, {
      session: human, readError: null, refresh, adopt: vi.fn(),
    })));
    expect(target.querySelector('[data-role="control"]')).toBeNull();
    expect(target.textContent).toContain('人工处理中');
  });
});
