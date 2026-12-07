import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cloudBrowserApi } from '@/lib/api/cloudBrowser';
import { ApiError } from '@/lib/api/transport';
import CloudBrowserViewer from './CloudBrowserViewer';

const clients: EventTarget[] = [];

vi.mock('@novnc/novnc', () => ({
  default: class extends EventTarget {
    constructor() {
      super();
      clients.push(this);
    }
    disconnect() { this.dispatchEvent(new Event('disconnect')); }
    focus() {}
  },
}));

let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;

beforeEach(() => {
  (globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  clients.length = 0;
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

async function mount(role: 'view' | 'control', onDisconnect = vi.fn(), epoch = 2, reconnectable = false) {
  await act(async () => {
    root.render(createElement(CloudBrowserViewer, { sessionId: 'browser', epoch, role, onDisconnect, reconnectable }));
  });
  await act(async () => { await vi.dynamicImportSettled(); });
}

async function advance(ms: number) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

it('uses a fresh ticket after a dropped view and keeps the connection on parent rerenders', async () => {
  const tickets = vi.spyOn(cloudBrowserApi, 'stream')
    .mockResolvedValueOnce({ path: '/api/cloud-browser/streams/first' })
    .mockResolvedValueOnce({ path: '/api/cloud-browser/streams/second' });
  const onDisconnect = vi.fn();

  await mount('view', onDisconnect);
  await act(async () => clients[0].dispatchEvent(new Event('connect')));
  await mount('view');
  expect(tickets).toHaveBeenCalledOnce();
  await act(async () => clients[0].dispatchEvent(new Event('disconnect')));
  expect(container.textContent).toContain('正在重连画面');
  await advance(1000);
  expect(tickets).toHaveBeenCalledTimes(2);
  expect(tickets.mock.calls[1]).toEqual(['browser', 'view', 2, expect.any(AbortSignal)]);
  expect(tickets.mock.calls[1][3]).not.toBe(tickets.mock.calls[0][3]);
  expect(onDisconnect).not.toHaveBeenCalled();
});

it('does not retry a changed epoch or a disconnected Agent takeover', async () => {
  const tickets = vi.spyOn(cloudBrowserApi, 'stream')
    .mockResolvedValueOnce({ path: '/api/cloud-browser/streams/first' })
    .mockRejectedValueOnce(new ApiError(409, 'cloud_browser_stream_not_available'));
  const onDisconnect = vi.fn();

  await mount('control', onDisconnect);
  await act(async () => clients[0].dispatchEvent(new Event('disconnect')));
  await advance(10_000);
  expect(tickets).toHaveBeenCalledOnce();
  expect(onDisconnect).toHaveBeenCalledOnce();

  await mount('control', onDisconnect, 3, true);
  expect(container.textContent).toContain('当前画面连接不可用');
  await advance(10_000);
  expect(tickets).toHaveBeenCalledTimes(2);
});

it('bounds quick failures and offers a manual retry once the budget is exhausted', async () => {
  const tickets = vi.spyOn(cloudBrowserApi, 'stream').mockRejectedValue(new ApiError(503, 'busy'));
  await mount('view');
  for (const delay of [1000, 2000, 4000, 8000]) await advance(delay);
  expect(tickets).toHaveBeenCalledTimes(5);
  await advance(20_000);
  expect(tickets).toHaveBeenCalledTimes(5);

  const retry = [...container.querySelectorAll('button')].find((button) => button.textContent?.includes('重连画面'));
  expect(retry).toBeDefined();
  await act(async () => retry!.click());
  expect(tickets).toHaveBeenCalledTimes(6);
});

it('cancels a pending reconnect when the viewer receives a new epoch', async () => {
  const tickets = vi.spyOn(cloudBrowserApi, 'stream')
    .mockResolvedValue({ path: '/api/cloud-browser/streams/new' });
  await mount('control', vi.fn(), 2, true);
  await act(async () => clients[0].dispatchEvent(new Event('disconnect')));
  expect(container.textContent).toContain('正在重连画面');

  await mount('control', vi.fn(), 3, true);
  await advance(10_000);
  expect(tickets.mock.calls.map((call) => call[2])).toEqual([2, 3]);
});
