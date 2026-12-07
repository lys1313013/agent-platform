import CloudBrowserToggle from '@/components/chat/CloudBrowserToggle';
import { browserAuthorizationFields, type BrowserAuthorization } from '@/lib/api/cloudBrowser';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { useChatStore } from '@/stores/chatStore';
import { usePetStore } from '@/stores/petStore';
import { useMessageQueue } from '@/hooks/useMessageQueue';
import { useChatStream } from '@/hooks/useChatStream';
import { handleUiActionEvent } from '@/hooks/useUiActionEvents';
import { buildPageContext } from '@/lib/uiActions/registry';
import type { ChatAttachment, FileAttachmentRef } from '@/lib/types';
import ChatRunNotice from '@/components/chat/ChatRunNotice';
import { useAgentDetails } from '@/components/agent-config/useAgentDetails';
import ChatWindow from '@/components/chat/ChatWindow';
import ChatHistorySidebar from '@/components/chat/ChatHistorySidebar';
import SandboxFilePanel from '@/components/chat/SandboxFilePanel';
import WebpagePreviewPanel from '@/components/chat/WebpagePreviewPanel';
import { Alert, App, Button, Tooltip } from 'antd';
import { PlusOutlined, DeleteOutlined } from '@ant-design/icons';

const ignoreAgentLookupError = () => {};

export default function ChatPage() {
  const { sessionId: urlSessionId } = useParams<{ sessionId?: string }>();
  const navigate = useNavigate();
  useEffect(() => {
    useChatStore.getState().setActiveSession(urlSessionId || null);
    void useChatStore.getState().refreshSessions();
  }, [urlSessionId]);
  const { activeSessionId, sessions, messages, messagesLoading, addMessage, createSession, renameSession, deleteSession } = useChatStore();
  const { message, modal } = App.useApp();
  const [creatingSession, setCreatingSession] = useState(false);
  // onDone 需要 flushNext，但 useChatStream 初始化早于 useMessageQueue —— 用 ref 打破循环依赖
  const flushNextRef = useRef<() => void>(() => {});

  const { run, stopping, resume, streaming, error, setError, turnSessionIdRef, sendTurn, interrupt, cloudBrowser } =
    useChatStream({
      cloudBrowser: true,
      desktopChatRoute: '/chat',
      onEvent: (event) => {
        // ui_* 页内操作事件统一进全局 store
        if (handleUiActionEvent(event)) return true;

        const type = event.type as string;
        usePetStore.getState().reportEvent(type, {
          sessionId: turnSessionIdRef.current ?? undefined,
          tool: type === 'tool_call' ? ((event.name as string) || undefined) : undefined,
          petAction:
            type === 'pet_action'
              ? {
                  name: (event.name as string) || undefined,
                  row: typeof event.row === 'number' ? (event.row as number) : undefined,
                }
              : undefined,
        });
        return false;
      },
      onDone: (_sid, { flush }) => {
        useChatStore.getState().refreshSessions();
        if (flush) flushNextRef.current();
      },
      onError: (err) => message.error(err),
    });

  // Codex-style message queue: while streaming, sent messages are queued and
  // flushed one by one as each turn completes.
  const handleSendRef = useRef<(content: string, attachments?: ChatAttachment[], files?: FileAttachmentRef[]) => Promise<void | boolean> | void>();
  const interruptStream = useCallback(() => {
    const stopped = interrupt();
    usePetStore.getState().reportEvent('interrupt', {
      sessionId: useChatStore.getState().activeSessionId ?? undefined,
    });
    return stopped;
  }, [interrupt]);
  const { queue, enqueue, remove: removeQueued, clear: clearQueue, flushNext, sendNow: sendQueuedNow } =
    useMessageQueue(
      (content, attachments, files) => { void handleSendRef.current?.(content, attachments, files); },
      interruptStream,
    );
  flushNextRef.current = flushNext;

  const handleSend = useCallback(
    async (content: string, attachments: ChatAttachment[] = [], fileAttachments: FileAttachmentRef[] = [], browser?: BrowserAuthorization, onSessionCreated?: (id: string) => void) => {
      let sessionId = browser?.sessionId || activeSessionId;

      // Create a new session if none is active
      if (!sessionId) {
        sessionId = await createSession(content.slice(0, 100));
        onSessionCreated?.(sessionId);
        navigate(`/chat/${sessionId}`, { replace: true });
      } else if (content.trim()) {
        const session = sessions.find((s) => s.id === sessionId);
        if (session && (!session.title || session.title === '新对话' || session.title === 'New Chat')) {
          renameSession(sessionId, content.slice(0, 100));
        }
      }

      if (!sessionId) {
        message.error('无法创建会话');
        return;
      }


      usePetStore.getState().startTask(sessionId, content);

      const accepted = await sendTurn({ session_id: sessionId, ...browserAuthorizationFields(browser), message: content, attachments, file_attachments: fileAttachments, page_context: browser && 'cloudSessionId' in browser ? undefined : buildPageContext() });
      if (!accepted) return false;
      addMessage(sessionId, {
        id: `msg-user-${Date.now()}`,
        role: 'user',
        content, attachments, file_attachments: fileAttachments,
        created_at: new Date().toISOString(),
      });
      return true;
    },
    [activeSessionId, sessions, navigate, createSession, renameSession, addMessage, message, sendTurn],
  );

  handleSendRef.current = handleSend;

  // Queue is tied to the session — switching sessions drops pending items.
  useEffect(() => {
    clearQueue();
  }, [activeSessionId, clearQueue]);

  const handleNewChat = async () => {
    if (creatingSession) return;
    setCreatingSession(true);
    try {
      const sid = await createSession('新对话');
      navigate(`/chat/${sid}`);
    } finally {
      setCreatingSession(false);
    }
  };

  const handleDeleteChat = () => {
    const sid = activeSessionId;
    if (!sid) return;
    modal.confirm({
      title: '删除对话？',
      content: '此操作无法撤销。',
      okText: '删除',
      okType: 'danger',
      cancelText: '取消',
      onOk: async () => {
        if (streaming.isStreaming && !await interruptStream()) return;
        await deleteSession(sid);
        navigate('/chat', { replace: true });
        usePetStore.getState().removeTask(sid);
      },
    });
  };

  const handleEditResend = useCallback((content: string, browser?: BrowserAuthorization) => {
    if (streaming.isStreaming) {
      enqueue(content, []);
      return;
    }
    void handleSend(content, [], [], browser);
  }, [streaming.isStreaming, enqueue, handleSend]);

  const handleStop = () => {
    // Stop only cancels the current turn; queued messages stay in the queue.
    interruptStream();
  };

  const handleEnsureSession = async () => {
    if (activeSessionId) return activeSessionId;
    const sid = await createSession('新对话');
    if (sid) navigate(`/chat/${sid}`, { replace: true });
    return sid || null;
  };

  const currentMessages = activeSessionId ? messages[activeSessionId] || [] : [];

  const activeSession = useMemo(
    () => sessions.find((s) => s.id === activeSessionId) ?? null,
    [sessions, activeSessionId],
  );

  const { agent: browserAgent } = useAgentDetails(activeSession?.agent_id ?? undefined, ignoreAgentLookupError);

  const cloudBrowserAvailable = !!browserAgent?.cloud_browser_enabled;

  return (
    <div className="flex flex-1 flex-col overflow-hidden">
      {/* Header with new chat button */}
      <div className="flex items-center justify-end gap-2 px-4 py-2 border-b border-border bg-card/50">
        <Tooltip title="删除对话">
          <Button
            danger
            icon={<DeleteOutlined />}
            onClick={handleDeleteChat}
            disabled={!activeSessionId}
            className="ml-auto"
            aria-label="删除对话"
          />
        </Tooltip>
        <Tooltip title="新对话">
          <Button
            type="primary"
            icon={<PlusOutlined />}
            onClick={handleNewChat}
            loading={creatingSession}
            aria-label="新对话"
          />
        </Tooltip>
        {(cloudBrowserAvailable || cloudBrowser.session) && <CloudBrowserToggle open={cloudBrowser.open} onToggle={cloudBrowser.toggle} className="shrink-0" />}
      </div>

      {/* Main content: sidebar + chat */}
      <div className="relative flex min-h-0 flex-1 overflow-clip">
        {/* History sidebar */}
        <ChatHistorySidebar />

        {/* Chat area */}
        <ChatWindow
          cloudBrowser={cloudBrowser}
          cloudBrowserAvailable={cloudBrowserAvailable}
          loading={messagesLoading}
          messages={{ messages: currentMessages, streaming, streamingMessageId: streaming.isStreaming ? run?.assistant_message_id : undefined, conversationId: activeSessionId, onNewChat: handleNewChat, onEditResend: handleEditResend }}
          status={<>
            <ChatRunNotice run={run} stopping={stopping} onResume={resume} />
            {error && (
              <div className="mx-auto max-w-3xl w-full px-4 pb-2">
                <Alert message={error} type="error" showIcon closable onClose={() => setError(null)} />
              </div>
            )}
          </>}
          input={{
            browserAvailable: !!activeSession?.agent_id,
            onSend: handleSend, onStop: handleStop, isStreaming: streaming.isStreaming, sessionId: activeSessionId, onEnsureSession: handleEnsureSession,
            queue, onQueue: enqueue, onQueueSendNow: sendQueuedNow, onQueueRemove: removeQueued,
          }}
        />

        {/* Sandbox file panel */}
        <SandboxFilePanel workspaceId={activeSession?.workspace_id ?? null} />

        {/* Webpage artifact preview panel */}
        <WebpagePreviewPanel />
      </div>
    </div>
  );
}
