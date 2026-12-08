import { describe, expect, it, vi } from 'vitest';
import { browserAuthorizationFields, browserWebSocketUrl, cloudBrowserApi, parseBrowserOrigins } from './cloudBrowser';
import { ApiError, request } from './transport';

vi.mock('./transport', async (importOriginal) => ({
  ...await importOriginal<typeof import('./transport')>(),
  request: vi.fn(),
}));

describe('cloud browser request construction', () => {
  it('sends only the browser authorization selected for the turn', () => {
    expect(browserAuthorizationFields()).toEqual({});
    expect(browserAuthorizationFields({ grantId: 'local', sessionId: 'chat' })).toEqual({ browser_grant_id: 'local' });
    expect(browserAuthorizationFields({ cloudSessionId: 'cloud', sessionId: 'chat' })).toEqual({ cloud_browser_session_id: 'cloud' });
  });

  it('opens only the current origin’s cookie-scoped gateway path', () => {
    const page = new URL('https://chat.example.test/portal/agents');
    const path = '/api/cloud-browser/streams/8f7d-0123';
    expect(browserWebSocketUrl(path, page)).toBe('wss://chat.example.test/api/cloud-browser/streams/8f7d-0123');
    for (const invalid of [
      'wss://other.example.test/api/cloud-browser/streams/id',
      '//other.example.test/api/cloud-browser/streams/id',
      '/api/cloud-browser/streams/../other',
      path + '?token=secret',
    ]) expect(() => browserWebSocketUrl(invalid, page)).toThrow();
  });

  it('omits a profile id when opening the account’s cloud browser', async () => {
    const { signal } = new AbortController();
    await cloudBrowserApi.open('chat', 'request-id', signal);
    expect(request).toHaveBeenCalledExactlyOnceWith('/cloud-browser/chats/chat/open', expect.objectContaining({
      body: JSON.stringify({ request_id: 'request-id' }), signal,
    }), { authRetry: 'never' });
  });

  it.each([
    ['cloud_browser_profile_storage_unavailable', 503, '无法保存登录状态'],
    ['cloud_browser_profile_in_use', 409, '正在其他对话中使用'],
    ['cloud_browser_profile_busy', 409, '登录资料仍被占用'],
    ['cloud_browser_session_active', 409, '当前对话已有云端浏览器'],
    ['cloud_browser_other_node', 409, '浏览器在另一个环境运行'],
    ['cloud_browser_node_identity_unavailable', 503, '无法识别云端浏览器节点'],
  ] as const)('explains opening failure %s', async (code, status, message) => {
    vi.mocked(request).mockRejectedValueOnce(new ApiError(status, 'Generic HTTP error', code));
    await expect(cloudBrowserApi.open('chat', 'request-id', new AbortController().signal)).rejects.toMatchObject({
      code, status, message: expect.stringContaining(message),
    });
  });

  it('normalizes individual origins added to a restricted session', () => {
    expect(parseBrowserOrigins('https://EXAMPLE.com:443, https://example.com http://other.test:8010')).toEqual([
      'https://example.com', 'http://other.test:8010',
    ]);
    for (const bad of ['', '*', 'https://example.com/path', 'https://me:password@example.com', 'https://*.example.com']) {
      expect(() => parseBrowserOrigins(bad)).toThrow();
    }
  });
});
