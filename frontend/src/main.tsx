import { initTheme } from '@/stores/themeStore';
import AntdProvider from '@/components/AntdProvider';

// Apply theme before React renders to avoid flash
initTheme();

import React from 'react';
import ReactDOM from 'react-dom/client';
import { createBrowserRouter, RouterProvider } from 'react-router-dom';
import DesktopChatNotice from '@/components/chat/DesktopChatNotice';
import { getDesktopBridge } from '@/lib/desktop';
import UnsavedChangesGuard from '@/components/UnsavedChangesGuard';
import App from './App';
import './styles/globals.css';

const DesktopServerSettings = React.lazy(() => import('@/components/DesktopServerSettings'));

function renderApplication() {
  if (window.location.protocol === 'agent-platform:' && window.agentDesktopSettings) {
    return (
      <AntdProvider>
        <React.Suspense fallback={<div role="status">加载中…</div>}>
          <DesktopServerSettings settings={window.agentDesktopSettings} />
        </React.Suspense>
      </AntdProvider>
    );
  }

  const desktop = getDesktopBridge();
  const router = createBrowserRouter([{ path: '*', element: (
    <AntdProvider><UnsavedChangesGuard />{desktop && <DesktopChatNotice />}<App /></AntdProvider>
  ) }]);
  desktop?.onOpenChat(pathname => { void router.navigate(pathname); });
  return <RouterProvider router={router} />;
}

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>{renderApplication()}</React.StrictMode>,
);
