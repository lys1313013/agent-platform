import { act, createElement, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import type { CloudBrowserSession } from '@/lib/api/cloudBrowser';
import ChatWindow from './ChatWindow';
import CloudBrowserToggle from './CloudBrowserToggle';

vi.mock('./ChatInput', () => ({
  default: ({ cloudBrowser, sendDisabled }: { cloudBrowser?: { cloudSessionId: string }; sendDisabled?: boolean }) =>
    createElement('button', { disabled: sendDisabled, 'data-browser': cloudBrowser?.cloudSessionId }, '发送'),
}));
vi.mock('./MessageList', () => ({ default: () => null }));
vi.mock('./CloudBrowserViewer', () => ({
  default: ({ role }: { role: string }) => createElement('canvas', { 'data-role': role }),
}));

it.each([
  ['手动浏览', true, 'control', 'browser'],
  ['只读预览', false, 'view', undefined],
] as const)('%s的窗口收起后保留原画面，普通消息可以发送', async (_mode, standalone, role, authorization) => {
  (globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;
  const session: CloudBrowserSession = {
    id: 'browser', chat_session_id: 'chat', standalone,
    status: standalone ? 'ready' : 'preview', control: standalone ? 'human' : 'agent',
    control_epoch: 1, handoff_id: null, expires_at: null, continuation_run_id: null,
    requires_review: false, allowed_actions: [role, 'stop'], reason: null, origins: ['*'],
  };
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  const onSend = vi.fn();
  function Harness() {
    const [open, setOpen] = useState(true);
    const toggle = () => setOpen((value) => !value);
    return createElement('div', {},
      createElement(CloudBrowserToggle, { open, onToggle: toggle }),
      createElement(ChatWindow, {
        cloudBrowserAvailable: true,
        cloudBrowser: {
          session, open, toggle, starting: false, loading: false, openError: undefined,
          readError: null, refresh: vi.fn(), adopt: vi.fn(), start: vi.fn(),
        },
        messages: { messages: [] },
        input: { onSend, sessionId: 'chat' },
      }),
    );
  }

  try {
    await act(async () => root.render(createElement(Harness)));
    const panel = container.querySelector<HTMLElement>('#cloud-browser-sidebar')!;
    const canvas = panel.querySelector(`canvas[data-role="${role}"]`);
    const send = container.querySelector<HTMLButtonElement>('.chat-window button')!;
    expect(canvas).toBeTruthy();
    expect(panel.hidden).toBe(false);
    expect(send.disabled).toBe(false);
    expect(send.dataset.browser).toBe(authorization);

    await act(async () => container.querySelector<HTMLButtonElement>('[aria-label="收起云端浏览器"]')!.click());
    expect(panel.hidden).toBe(true);
    expect(panel.querySelector('canvas')).toBe(canvas);
    expect(send.disabled).toBe(false);
    expect(send.dataset.browser).toBeUndefined();

    await act(async () => container.querySelector<HTMLButtonElement>('[aria-label="打开云端浏览器"]')!.click());
    expect(panel.hidden).toBe(false);
    expect(panel.querySelector('canvas')).toBe(canvas);
    expect(send.dataset.browser).toBe(authorization);
  } finally {
    await act(async () => root.unmount());
    container.remove();
  }
});

it('shows only the new attempt when reopening an expired session', async () => {
  (globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;
  const session: CloudBrowserSession = {
    id: 'old-browser', chat_session_id: 'chat', status: 'closed', control: 'agent', control_epoch: 1,
    handoff_id: null, expires_at: null, continuation_run_id: null, requires_review: false,
    allowed_actions: [], reason: 'expired', origins: ['*'],
  };
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  const render = (starting = false, openError?: string) => root.render(createElement(ChatWindow, {
    cloudBrowserAvailable: true,
    cloudBrowser: {
      session, open: true, toggle: vi.fn(), starting, loading: false, openError,
      readError: null, refresh: vi.fn(), adopt: vi.fn(), start: vi.fn(),
    },
    messages: { messages: [] },
    input: { onSend: vi.fn(), sessionId: 'chat' },
  }));

  try {
    await act(async () => render());
    const panel = container.querySelector('#cloud-browser-sidebar')!;
    expect(panel.textContent).toContain('浏览器已结束');
    expect(panel.textContent).toContain('会话已到期');
    await act(async () => render(true));
    expect(panel.textContent).toBe('云端浏览器正在打开浏览器');

    await act(async () => render(false, '云端浏览器暂时无法连接'));
    expect(panel.querySelector('[role="alert"]')?.textContent).toContain('云端浏览器暂时无法连接');
    expect(panel.textContent).not.toMatch(/浏览器已结束|会话已到期|正在打开浏览器/);
  } finally {
    await act(async () => root.unmount());
    container.remove();
  }
});

it('resizes the pane with a captured pointer and arrow keys without replacing the canvas', async () => {
  (globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;
  const session: CloudBrowserSession = {
    id: 'browser', chat_session_id: 'chat', status: 'ready', control: 'human', standalone: true,
    control_epoch: 1, handoff_id: null, expires_at: null, continuation_run_id: null,
    requires_review: false, allowed_actions: ['control', 'stop'], reason: null, origins: ['*'],
  };
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  const pointer = (type: string, clientX: number) => {
    const event = new MouseEvent(type, { bubbles: true, button: 0, clientX, cancelable: true });
    Object.defineProperty(event, 'pointerId', { value: 7 });
    return event;
  };
  try {
    await act(async () => root.render(createElement(ChatWindow, {
      cloudBrowserAvailable: true,
      cloudBrowser: {
        session, open: true, toggle: vi.fn(), starting: false, loading: false,
        openError: undefined, readError: null, refresh: vi.fn(), adopt: vi.fn(), start: vi.fn(),
      },
      messages: { messages: [] },
      input: { onSend: vi.fn(), sessionId: 'chat' },
    })));
    const layout = container.querySelector<HTMLElement>('.chat-window-with-browser')!;
    const handle = container.querySelector<HTMLElement>('[role="separator"]')!;
    const panel = container.querySelector('#cloud-browser-sidebar')!;
    const canvas = panel.querySelector('canvas');
    vi.spyOn(layout, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 0, 1000, 500));
    vi.spyOn(panel, 'getBoundingClientRect').mockImplementation(() => {
      const override = layout.style.getPropertyValue('--chat-browser-width');
      return new DOMRect(0, 0, override ? parseFloat(override) * 10 : 490, 500);
    });
    handle.setPointerCapture = vi.fn();

    await act(async () => handle.dispatchEvent(pointer('pointerdown', 510)));
    expect(handle.setPointerCapture).toHaveBeenCalledWith(7);
    expect(handle.getAttribute('data-dragging')).toBe('true');
    await act(async () => handle.dispatchEvent(pointer('pointermove', 400)));
    expect(layout.style.getPropertyValue('--chat-browser-width')).toBe('60%');
    await act(async () => handle.dispatchEvent(pointer('lostpointercapture', 400)));
    expect(handle.hasAttribute('data-dragging')).toBe(false);

    await act(async () => handle.dispatchEvent(new KeyboardEvent('keydown', {
      key: 'ArrowRight', bubbles: true, cancelable: true,
    })));
    expect(layout.style.getPropertyValue('--chat-browser-width')).toBe('58.4%');
    expect(panel.querySelector('canvas')).toBe(canvas);
  } finally {
    await act(async () => root.unmount());
    container.remove();
  }
});
