import CloudBrowserToggle from '@/components/chat/CloudBrowserToggle';
import { browserAuthorizationFields, type BrowserAuthorization } from '@/lib/api/cloudBrowser';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useParams, useNavigate, useOutletContext } from 'react-router-dom';
import { useChatStore } from '@/stores/chatStore';
import { portalApi } from '@/lib/api';
import { useMessageQueue } from '@/hooks/useMessageQueue';
import { captureChatDraftPromotion } from '@/hooks/useChatDraft';
import { useChatStream } from '@/hooks/useChatStream';
import ChatRunNotice from '@/components/chat/ChatRunNotice';
import ChatWindow from '@/components/chat/ChatWindow';
import SessionSidebar from '@/components/chat/SessionSidebar';
import BrandLogo from '@/components/BrandLogo';
import type { PortalOutletContext } from '@/components/layout/PortalLayout';
import { useMobileChatViewport } from '@/hooks/useMobileChatViewport';
import { Alert, App, Button, Drawer, Skeleton } from 'antd';
import { PlusOutlined, ArrowLeftOutlined, MenuOutlined } from '@ant-design/icons';
import type { PortalAgent, ChatAttachment } from '@/lib/types';
import { getAgentIcon } from '@/lib/agent-icons';
import PortalAgentSwitcher from './PortalAgentSwitcher';
import './PortalChatPage.css';

/**
 * 用户端门户对话页：纯净聊天（无斜杠命令 / workspace / 沙箱面板 / 渠道重连 /
 * agent 配置），复用 useChatStream 事件协议。
 */
export default function PortalChatPage() {
  const { agentId, sessionId: urlSessionId } = useParams<{ agentId: string; sessionId?: string }>();
  if (!agentId) return null;
  return <PortalAgentChat key={agentId} agentId={agentId} activeSessionId={urlSessionId ?? null} />;
}

function PortalAgentChat({ agentId, activeSessionId }: { agentId: string; activeSessionId: string | null }) {
  const navigate = useNavigate();
  const { navigation } = useOutletContext<PortalOutletContext>();
  const chatRef = useRef<HTMLDivElement>(null);
  const isMobile = useMobileChatViewport(chatRef);
  const [menuOpen, setMenuOpen] = useState(false);
  const { sessions, messages, messagesLoading, createSession, renameSession, loadSessions, refreshSessions, setActiveSession } = useChatStore();
  const { message } = App.useApp();
  const [creatingSession, setCreatingSession] = useState(false);
  const creatingSessionRef = useRef(false);
  const mountedRef = useRef(false);
  const [agent, setAgent] = useState<PortalAgent | null>(null);
  const [agentLoading, setAgentLoading] = useState(true);
  useEffect(() => { setMenuOpen(false); }, [isMobile, activeSessionId]);
  // onDone 需要 flushNext，但 useChatStream 初始化早于 useMessageQueue —— 用 ref 打破循环依赖
  const flushNextRef = useRef<() => void>(() => {});

  const draftScope = `portal-agent:${agentId}`;
  const openSession = useCallback((id: string) => {
    navigate(`/portal/agents/${agentId}/chat/${id}`, { replace: true });
  }, [agentId, navigate]);

  const { run, stopping, resume, streaming, error, setError, sendTurn, pendingNewMessage, interrupt, cloudBrowser } =
    useChatStream({
      sessionId: activeSessionId,
      cloudBrowser: true,
      onEnsureBrowserChat: () => {
        const promote = captureChatDraftPromotion(draftScope);
        return createPortalSession('新对话', id => {
          promote(id);
          openSession(id);
        });
      },
      desktopChatRoute: `/portal/agents/${agentId}/chat`,
      onDone: (_sid, { flush }) => {
        refreshSessions(agentId);
        if (flush) flushNextRef.current();
      },
      onError: (err) => message.error(err),
    });

  // Codex-style message queue: while streaming, sent messages are queued and
  // flushed one by one as each turn completes.
  const handleSendRef = useRef<(content: string, attachments?: ChatAttachment[]) => Promise<boolean> | boolean>();
  const { queue, enqueue, remove: removeQueued, clear: clearQueue, flushNext, sendNow: sendQueuedNow } =
    useMessageQueue(
      (content, attachments) => { void handleSendRef.current?.(content, attachments); },
      interrupt,
    );
  flushNextRef.current = flushNext;

  // Load agent info（门户脱敏接口）
  useEffect(() => {
    let active = true;
    mountedRef.current = true;
    setAgentLoading(true);
    portalApi
      .getAgent(agentId)
      .then((detail) => { if (active) setAgent(detail); })
      .catch((err) => { if (active) message.error(`加载智能体失败：${err.message}`); })
      .finally(() => { if (active) setAgentLoading(false); });
    return () => {
      active = false;
      mountedRef.current = false;
    };
  }, [agentId, message]);

  // Sync URL → store（同 AgentChatPage：无 sessionId 时清空残留会话）
  useEffect(() => {
    if (activeSessionId !== useChatStore.getState().activeSessionId) {
      setActiveSession(activeSessionId);
    }
  }, [activeSessionId, setActiveSession]);

  // 只在 agent 变化时加载会话列表（点击历史项仅改 URL，不重新拉取）
  useEffect(() => {
    if (activeSessionId) {
      refreshSessions(agentId, { source: 'chat' });
    } else {
      loadSessions(agentId, { source: 'chat' });
    }
  }, [agentId]); // eslint-disable-line react-hooks/exhaustive-deps

  const createPortalSession = useCallback(async (title: string, onCreated: ((id: string) => void) | null = openSession) => {
    if (!mountedRef.current || creatingSessionRef.current) return null;
    creatingSessionRef.current = true;
    setCreatingSession(true);
    try {
      const id = await createSession(title, agentId);
      if (!id || !mountedRef.current) return null;
      onCreated?.(id);
      return id;
    } finally {
      creatingSessionRef.current = false;
      setCreatingSession(false);
    }
  }, [agentId, createSession, openSession]);

  const handleSend = useCallback(
    (content: string, attachments: ChatAttachment[] = [], _files?: unknown, browser?: BrowserAuthorization, onSessionCreated?: (id: string) => void) => {
      if (!mountedRef.current || !agent || creatingSessionRef.current) return false;
      const sessionId = browser?.sessionId || activeSessionId;
      if (sessionId && content.trim()) {
        const session = sessions.find((s) => s.id === sessionId);
        if (session && (!session.title || session.title === '新对话' || session.title === 'New Chat')) {
          renameSession(sessionId, content.slice(0, 100));
        }
      }
      return sendTurn({
        session_id: sessionId, ...browserAuthorizationFields(browser),
        agent_id: agentId,
        message: content,
        attachments: attachments.length > 0 ? attachments : null,
      }, {
        createSession: async () => {
          const title = content.slice(0, 100) || (attachments.length > 0 ? '文件消息' : '新对话');
          const id = await createPortalSession(title, null);
          if (!id && mountedRef.current) message.error('无法创建会话');
          return id;
        },
        prepare: request => {
          if (!sessionId) {
            onSessionCreated?.(request.session_id);
            openSession(request.session_id);
          }
          return request;
        },
      });
    },
    [activeSessionId, sessions, agent, agentId, createPortalSession, openSession, renameSession, message, sendTurn],
  );

  handleSendRef.current = handleSend;

  // Queue is tied to the session — switching sessions drops pending items.
  useEffect(() => {
    clearQueue();
  }, [activeSessionId, clearQueue]);

  const handleNewChat = async () => {
    try {
      await createPortalSession('新对话');
    } catch (error) {
      message.error(error instanceof Error ? error.message : '创建会话失败，请重试');
    }
  };

  const handleSwitchAgent = (id: string) => {
    if (creatingSessionRef.current) return;
    navigate(`/portal/agents/${id}/chat`);
  };

  const handleEditResend = useCallback((content: string, browser?: BrowserAuthorization) => {
    if (streaming.isStreaming) {
      enqueue(content, []);
      return;
    }
    void handleSend(content, [], [], browser);
  }, [streaming.isStreaming, enqueue, handleSend]);

  const handleStarterPrompt = (prompt: string) => {
    if (streaming.isStreaming) {
      enqueue(prompt, []);
      return;
    }
    handleSend(prompt);
  };

  const cloudBrowserAvailable = !!agent?.cloud_browser_enabled;
  const currentMessages = activeSessionId ? messages[activeSessionId] || [] : pendingNewMessage ? [pendingNewMessage] : [];
  const conversationTitle = sessions.find(s => s.id === activeSessionId)?.title || agent?.description;
  const agentIcon = agent?.icon || 'robot';

  return (
    <div ref={chatRef} className="portal-chat flex min-h-0 flex-1 flex-col overflow-hidden">
      <Drawer
        title="导航与对话"
        placement="left"
        open={isMobile && menuOpen}
        onClose={() => setMenuOpen(false)}
        size="min(340px, 88vw)"
        rootClassName="portal-mobile-drawer"
        styles={{ body: { padding: 0, display: 'flex', flexDirection: 'column', overflow: 'hidden' } }}
      >
        <div className="portal-mobile-navigation">
          <Button type="text" icon={<ArrowLeftOutlined />} onClick={() => navigate('/portal')}>智能体列表</Button>
          {navigation}
        </div>
        <SessionSidebar agentId={agentId} portal embeddedOpen={isMobile && menuOpen} onSelect={() => setMenuOpen(false)} />
      </Drawer>
      <div className="portal-chat-header">
        <Button
          type="text"
          size="small"
          icon={isMobile ? <MenuOutlined /> : <ArrowLeftOutlined />}
          onClick={() => {
            if (isMobile) setMenuOpen(true);
            else navigate('/portal');
          }}
          className="portal-menu-button !px-1.5 text-muted-foreground"
          aria-label={isMobile ? '打开导航与对话历史' : '返回智能体列表'}
          aria-expanded={isMobile ? menuOpen : undefined}
        />
        <span className="portal-agent-icon">{isMobile && agentIcon === 'robot' ? <BrandLogo className="h-10 w-10" /> : getAgentIcon(agentIcon)}</span>
        <div className="min-w-0 flex-1">
          <div className="portal-agent-heading flex items-center gap-2">
            {agentLoading ? <Skeleton.Input active size="small" style={{ width: 120, maxWidth: '100%' }} /> : (
              <h2 className="min-w-0">
                <PortalAgentSwitcher agentId={agentId} agentName={agent?.name} disabled={creatingSession} onSelect={handleSwitchAgent} />
              </h2>
            )}
            {!isMobile && <span className="portal-agent-badge">智能体</span>}
          </div>
          <p className="portal-conversation-title" title={conversationTitle || undefined}>
            {isMobile ? '智能体' : conversationTitle || '开启一段新的对话'}
          </p>
        </div>
        <div className="ml-auto flex shrink-0 items-center gap-1">
          <Button
            type="text"
            className="portal-new-chat"
            icon={<PlusOutlined />}
            onClick={handleNewChat}
            loading={creatingSession}
            disabled={!agent}
            aria-label="新对话"
          >{!isMobile && <span>新对话</span>}</Button>
          {(cloudBrowserAvailable || cloudBrowser.session) && <CloudBrowserToggle open={cloudBrowser.open} onToggle={cloudBrowser.toggle} className="shrink-0" />}
        </div>
      </div>

      {/* Main content: session sidebar + chat area */}
      <div className="relative flex min-h-0 flex-1 overflow-clip">
        {!isMobile && <SessionSidebar agentId={agentId} portal />}

        <ChatWindow
          cloudBrowser={cloudBrowser}
          cloudBrowserAvailable={cloudBrowserAvailable}
          loading={messagesLoading || agentLoading}
          messages={{ messages: currentMessages, streaming, streamingMessageId: streaming.isStreaming ? run?.assistant_message_id : undefined, conversationId: activeSessionId, agent, onEditResend: handleEditResend }}
          status={<>
            <ChatRunNotice run={run} stopping={stopping} onResume={resume} />
            {error && (
              <div className="mx-auto max-w-3xl w-full px-4 pb-2">
                <Alert message={error} type="error" showIcon closable onClose={() => setError(null)} />
              </div>
            )}
          </>}
          input={{
            draftScope,
            browserAvailable: agent?.local_browser_enabled,
            disabled: !agent,
            onEnsureSession: async () => activeSessionId ?? createPortalSession('新对话'),
            portal: true, onSend: handleSend, onStop: interrupt, isStreaming: streaming.isStreaming, sessionId: activeSessionId, starterPrompts: agent?.starter_prompts ?? undefined, onStarterPromptClick: handleStarterPrompt,
            queue, onQueue: enqueue, onQueueSendNow: sendQueuedNow, onQueueRemove: removeQueued,
          }}
        />
      </div>
    </div>
  );
}
