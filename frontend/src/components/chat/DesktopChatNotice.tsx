import { useEffect } from 'react';
import { Button, notification } from 'antd';
import { matchPath, useLocation, useNavigate } from 'react-router-dom';
import { getDesktopBridge } from '@/lib/desktop';

function chatSessionId(pathname: string) {
  const match = matchPath('/chat/:sessionId', pathname)
    ?? matchPath('/agents/:agentId/chat/:sessionId', pathname)
    ?? matchPath('/portal/agents/:agentId/chat/:sessionId', pathname);
  return match?.params.sessionId;
}

export default function DesktopChatNotice() {
  const [notice, contextHolder] = notification.useNotification({ placement: 'topRight', maxCount: 3 });
  const navigate = useNavigate();
  const currentSessionId = chatSessionId(useLocation().pathname);

  useEffect(() => {
    if (currentSessionId) notice.destroy(currentSessionId);

    return getDesktopBridge()?.onChatNotice(pathname => {
      const sessionId = chatSessionId(pathname);
      if (!sessionId || sessionId === currentSessionId) return;

      notice.info({
        key: sessionId,
        title: '智能体已回复',
        duration: 0,
        actions: <Button type="link" onClick={() => void navigate(pathname)}>查看对话</Button>,
      });
    });
  }, [currentSessionId, navigate, notice]);

  return contextHolder;
}
