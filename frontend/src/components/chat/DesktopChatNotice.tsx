import { useEffect } from 'react';
import { Button, notification } from 'antd';
import { useNavigate } from 'react-router-dom';

export default function DesktopChatNotice() {
  const [notice, contextHolder] = notification.useNotification({ placement: 'topRight', maxCount: 3 });
  const navigate = useNavigate();

  useEffect(() => window.aioDesktop?.onChatNotice(pathname => {
    notice.info({
      key: pathname,
      title: '智能体已回复',
      duration: 0,
      actions: <Button type="link" onClick={() => {
        void navigate(pathname);
        notice.destroy(pathname);
      }}>查看对话</Button>,
    });
  }), [navigate, notice]);

  return contextHolder;
}
