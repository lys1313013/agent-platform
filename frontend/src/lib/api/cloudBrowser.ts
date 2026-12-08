import { ApiError, request } from './transport';
import type { BrowserAuthorization as LocalBrowserAuthorization } from './localBrowser';

export type BrowserAuthorization = LocalBrowserAuthorization | { cloudSessionId: string; sessionId: string };

export function browserAuthorizationFields(browser?: BrowserAuthorization) {
  if (!browser) return {};
  return 'cloudSessionId' in browser
    ? { cloud_browser_session_id: browser.cloudSessionId }
    : { browser_grant_id: browser.grantId };
}

export interface CloudBrowserSession {
  id: string;
  chat_session_id: string;
  status: 'reserved' | 'starting' | 'ready' | 'preview' | 'closing' | 'closed' | 'failed';
  control: 'agent' | 'pausing' | 'waiting_user' | 'human' | 'resuming';
  control_epoch: number;
  handoff_id: string | null;
  expires_at: string | null;
  continuation_run_id: string | null;
  requires_review: boolean;
  allowed_actions: Array<'view' | 'takeover' | 'control' | 'return' | 'origins' | 'stop'>;
  reason: string | null;
  origins: string[];
  standalone?: boolean;
  origin?: string | null;
  profile_snapshot_status?: 'saved' | 'not_saved' | null;
}

export type BrowserStreamRole = 'view' | 'control';

const base = '/cloud-browser';
const sessionPath = (id: string) => `/sessions/${encodeURIComponent(id)}`;
const post = <T>(path: string, data: unknown = {}, signal?: AbortSignal) => request<T>(
  base + path, { method: 'POST', body: JSON.stringify(data), signal }, { authRetry: 'never' },
);

const openErrors: Record<string, string> = {
  cloud_browser_disabled: '云端浏览器服务未启用。',
  cloud_browser_profile_storage_unavailable: '云端浏览器暂时无法保存登录状态，请稍后重试。',
  cloud_browser_profile_in_use: '云端浏览器正在其他对话中使用，结束后即可重试。',
  cloud_browser_profile_busy: '浏览器登录资料仍被占用，等原浏览器退出后再重试。',
  cloud_browser_session_active: '当前对话已有云端浏览器，请等待任务完成或停止浏览器后重试。',
  cloud_browser_other_node: '当前对话的浏览器在另一个环境运行，请回到原环境结束后重试。',
  cloud_browser_node_identity_unavailable: '暂时无法识别云端浏览器节点，请稍后重试。',
  cloud_browser_node_unavailable: '云端浏览器节点暂时无法连接，请稍后重试。',
};

async function openBrowser(chatId: string, requestId: string, signal: AbortSignal) {
  try {
    return await post<CloudBrowserSession>(`/chats/${encodeURIComponent(chatId)}/open`, { request_id: requestId }, signal);
  } catch (error) {
    if (error instanceof ApiError && error.code && Object.prototype.hasOwnProperty.call(openErrors, error.code)) {
      throw new ApiError(error.status, openErrors[error.code], error.code);
    }
    throw error;
  }
}

export const cloudBrowserApi = {
  current: (chatId: string, signal?: AbortSignal) => request<CloudBrowserSession | null>(
    `${base}/chats/${encodeURIComponent(chatId)}/session`, { cache: 'no-store', signal },
  ),
  open: openBrowser,
  takeover: (session: CloudBrowserSession, requestId: string, signal?: AbortSignal) => post<CloudBrowserSession>(
    `${sessionPath(session.id)}/takeover`, { request_id: requestId, expected_epoch: session.control_epoch }, signal,
  ),
  returnToAgent: (session: CloudBrowserSession, requestId: string, reviewed: boolean, signal?: AbortSignal) => post<CloudBrowserSession>(
    `${sessionPath(session.id)}/handoffs/${encodeURIComponent(session.handoff_id!)}/return`,
    { request_id: requestId, expected_epoch: session.control_epoch, result_reviewed: reviewed }, signal,
  ),
  stop: (id: string, signal?: AbortSignal) => post<CloudBrowserSession>(`${sessionPath(id)}/stop`, {}, signal),
  origins: (id: string, origins: string[], signal?: AbortSignal) => post<CloudBrowserSession>(
    `${sessionPath(id)}/origins`, { origins }, signal,
  ),
  stream: (id: string, role: BrowserStreamRole, epoch: number, signal: AbortSignal) => post<{ path: string }>(
    `${sessionPath(id)}/streams`, { role, control_epoch: epoch }, signal,
  ),
};

export function parseBrowserOrigins(value: string): string[] {
  const entries = value.trim().split(/[\s,，]+/).filter(Boolean);
  if (entries.length === 0) throw new Error('请输入网站来源');
  return [...new Set(entries.map((entry) => {
    let url: URL;
    try {
      url = new URL(entry);
    } catch {
      throw new Error('请输入完整的网站来源，例如 https://example.com');
    }
    if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password
      || url.pathname !== '/' || url.search || url.hash || url.hostname.includes('*')) {
      throw new Error('请输入网站来源，格式为协议、域名和可选端口');
    }
    return url.origin;
  }))];
}

export function browserWebSocketUrl(path: string, page: Location | URL = window.location): string {
  // Permit only an opaque gateway stream identifier on this application's origin.
  if (!/^\/api\/cloud-browser\/streams\/[a-zA-Z0-9_-]+$/.test(path)) {
    throw new Error('浏览器画面连接路径无效');
  }
  const url = new URL(path, page.origin);
  url.protocol = page.protocol === 'https:' ? 'wss:' : 'ws:';
  return url.href;
}
