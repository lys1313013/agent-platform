import { initTheme } from '@/stores/themeStore';
import AntdProvider from '@/components/AntdProvider';

// Apply theme before React renders to avoid flash
initTheme();

import React from 'react';
import ReactDOM from 'react-dom/client';
import { createBrowserRouter, RouterProvider } from 'react-router-dom';
import DesktopChatNotice from '@/components/chat/DesktopChatNotice';
import UnsavedChangesGuard from '@/components/UnsavedChangesGuard';
import App from './App';
import './styles/globals.css';

const DesktopServerSettings = React.lazy(() => import('@/components/DesktopServerSettings'));

function renderApplication() {
  if (window.location.protocol === 'aio:' && window.aioDesktopSettings) {
    return (
      <AntdProvider>
        <React.Suspense fallback={<div role="status">加载中…</div>}>
          <DesktopServerSettings settings={window.aioDesktopSettings} />
        </React.Suspense>
      </AntdProvider>
    );
  }

  const router = createBrowserRouter([{ path: '*', element: (
    <AntdProvider><UnsavedChangesGuard />{window.aioDesktop && <DesktopChatNotice />}<App /></AntdProvider>
  ) }]);
  window.aioDesktop?.onOpenChat(pathname => { void router.navigate(pathname); });
  return <RouterProvider router={router} />;
}

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>{renderApplication()}</React.StrictMode>,
);
