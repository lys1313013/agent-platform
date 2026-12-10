import { isCloudBrowserActive, type useCloudBrowserSession } from '@/hooks/useCloudBrowserSession';
import CloudBrowserPanel from './CloudBrowserPanel';
import CloudBrowserResizeHandle from './CloudBrowserResizeHandle';
import type { ReactNode } from 'react';
import { Alert, Button, Spin } from 'antd';
import type { BrowserAuthorization } from '@/lib/api/cloudBrowser';
import type { ChatDisplayMessage } from '@/lib/types';
import ChatInput, { type ChatInputProps } from './ChatInput';
import MessageList, { type MessageListProps } from './MessageList';

interface Props<T extends ChatDisplayMessage> {
  messages: Omit<MessageListProps<T>, 'onEditResend'> & {
    onEditResend?: (content: string, browser?: BrowserAuthorization) => void;
  };
  input: ChatInputProps;
  loading?: boolean;
  status?: ReactNode;
  cloudBrowserAvailable?: boolean;
  cloudBrowser?: ReturnType<typeof useCloudBrowserSession>;
}

/** Shared conversation surface; pages own transport and participant scheduling. */
export default function ChatWindow<T extends ChatDisplayMessage>({ messages, input, loading, status, cloudBrowserAvailable, cloudBrowser }: Props<T>) {
  const browserSession = cloudBrowser?.session;
  const browserOpen = !!cloudBrowser?.open && (!!cloudBrowserAvailable || !!browserSession);
  const standalone = browserSession?.standalone && browserSession.status === 'ready' && browserSession.control === 'human';
  const browserAuthorization = browserOpen && standalone
    ? { cloudSessionId: browserSession.id, sessionId: browserSession.chat_session_id } : undefined;
  const browserEnded = !browserSession || browserSession.status === 'closed' || browserSession.status === 'failed';
  const previewExpired = browserSession?.status === 'preview' && !!browserSession.expires_at
    && Date.parse(browserSession.expires_at) <= Date.now();
  const replacingEndedBrowser = (browserEnded || previewExpired) && (cloudBrowser?.starting || !!cloudBrowser?.openError);
  const showBrowser = !!browserSession && !replacingEndedBrowser;
  const browserActive = !standalone && isCloudBrowserActive(browserSession ?? null)
    && browserSession?.status !== 'preview'
    && (browserSession?.status !== 'reserved' || !!input.isStreaming);
  const sendDisabled = input.sendDisabled || browserActive || cloudBrowser?.starting;
  const editResend = sendDisabled || (browserAuthorization && input.isStreaming) ? undefined : messages.onEditResend;
  const conversation = <div className="chat-window flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
    {loading && messages.messages.length === 0
      ? <div className="flex flex-1 items-center justify-center"><Spin size="large" /></div>
      : <MessageList {...messages} onEditResend={editResend && ((content) => editResend(content, browserAuthorization))} />}
    {status}
    <ChatInput
      {...input}
      cloudBrowser={browserAuthorization}
      cloudBrowserActive={browserActive}
      sendDisabled={sendDisabled}
      hideSubmittedDraft={messages.messages.some(message => message.sending)}
    />
  </div>;
  if (!cloudBrowser) return conversation;

  return <div className="chat-window-with-browser">
    {conversation}
    <CloudBrowserResizeHandle hidden={!browserOpen} />
    <aside id="cloud-browser-sidebar" className="cloud-browser-panel" aria-label="云端浏览器画面" hidden={!browserOpen}>
      {showBrowser && <CloudBrowserPanel
        key={browserSession.id}
        session={browserSession}
        visible={browserOpen}
        readError={cloudBrowser.readError}
        refresh={cloudBrowser.refresh}
        adopt={cloudBrowser.adopt}
      />}
      {(browserEnded || cloudBrowser.starting || cloudBrowser.openError) && <>
        {!showBrowser && <div className="cloud-browser-toolbar">
          <span className="cloud-browser-toolbar-title">云端浏览器</span>
        </div>}
        {cloudBrowser.openError && <Alert
          className="cloud-browser-error"
          type="error"
          title={cloudBrowser.openError}
          action={<Button size="small" onClick={() => void cloudBrowser.start()}>重试</Button>}
        />}
        {!browserSession && !cloudBrowser.starting && !cloudBrowser.openError && cloudBrowser.readError && <Alert
          className="cloud-browser-error"
          type="warning"
          title={cloudBrowser.readError}
          action={<Button size="small" onClick={() => void cloudBrowser.refresh()}>刷新状态</Button>}
        />}
        {(cloudBrowser.starting || (!cloudBrowser.openError && cloudBrowser.loading)) && <div className="grid flex-1 place-content-center gap-2 p-3 text-center text-sm text-muted-foreground" role="status">
          <Spin /><span>{cloudBrowser.starting ? '正在打开浏览器' : '正在加载浏览器状态'}</span>
        </div>}
        {cloudBrowserAvailable && browserEnded && !cloudBrowser.starting && !cloudBrowser.loading
          && !cloudBrowser.openError && !cloudBrowser.readError && <div className="grid flex-1 place-content-center p-3">
          <Button size="small" color="default" variant="filled" onClick={() => void cloudBrowser.start()}>启动浏览器</Button>
        </div>}
      </>}
    </aside>
  </div>;
}
