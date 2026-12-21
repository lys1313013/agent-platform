import { tenantSwitched } from '@/lib/auth';
import { confirmDiscardChanges, clearUnsavedChanges } from '@/hooks/useUnsavedChanges';
import { useEffect, useState, type ReactNode } from 'react';
import { Link, Outlet, useLocation, useNavigate } from 'react-router-dom';
import { useAuthStore } from '@/stores/authStore';
import {
  LogoutOutlined,
  SettingOutlined,
  UserOutlined,
  GlobalOutlined,
  BgColorsOutlined,
} from '@ant-design/icons';
import { Dropdown, Avatar, Modal, Select, App } from 'antd';
import type { MenuProps } from 'antd';
import { settingsApi } from '@/lib/api';
import { SkinPickerContent } from '@/components/SkinPicker';
import BrandLogo from '@/components/BrandLogo';

export interface PortalOutletContext { navigation: ReactNode }

/**
 * 用户端对话门户布局：仅顶栏（品牌 / 租户 / 用户菜单），无管理端侧边菜单，
 * 不挂载宠物挂件与页内自动化（VirtualCursor / uiActions runner）。
 */
export default function PortalLayout() {
  const { logout, username, tenantName, permissions } = useAuthStore();
  const { message } = App.useApp();
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const isAgentChat = /^\/portal\/agents\/[^/]+\/chat(?:\/|$)/.test(pathname);
  const [skinOpen, setSkinOpen] = useState(false);
  const [tenantOptions, setTenantOptions] = useState<Array<{
    id: string;
    name: string;
    is_active: boolean;
    is_current: boolean;
  }>>([]);

  useEffect(() => {
    settingsApi.listTenants().then(setTenantOptions).catch(() => {});
  }, []);

  const canUse = permissions.includes('resources.own');
  const userMenuItems: MenuProps['items'] = [
    ...(canUse ? [{ key: 'workbench', label: '个人工作台', onClick: () => navigate('/agents') }, { key: 'channels', label: '渠道管理', onClick: () => navigate('/channels') }] : []),
    {
      key: 'appearance',
      icon: <BgColorsOutlined />,
      label: '外观与主题',
      onClick: () => setSkinOpen(true),
    },
    {
      key: 'settings',
      icon: <SettingOutlined />,
      label: '设置',
      onClick: () => navigate('/settings'),
    },
    { type: 'divider' },
    {
      key: 'logout',
      icon: <LogoutOutlined />,
      label: '退出登录',
      danger: true,
      onClick: () => { if (confirmDiscardChanges()) void logout(); },
    },
  ];

  const navigation = (
    <div className="flex items-center gap-2">
      <Link to="/portal/rooms" className="rounded-lg px-2 py-1.5 text-sm text-primary hover:bg-muted">聊天室</Link>
      <Link to="/portal/skills" className="rounded-lg px-2 py-1.5 text-sm text-primary hover:bg-muted">我的技能</Link>
      {tenantOptions.length > 1 ? (
        <Select
          aria-label="当前租户"
          size="small"
          className="min-w-32 max-w-52"
          value={tenantOptions.find((tenant) => tenant.is_current)?.id}
          options={tenantOptions
            .filter((tenant) => tenant.is_active)
            .map((tenant) => ({ value: tenant.id, label: tenant.name }))}
          onChange={async (tenantId) => {
            if (!confirmDiscardChanges()) return;
            try { await settingsApi.switchTenant(tenantId); tenantSwitched(); clearUnsavedChanges(); window.location.reload(); }
            catch (error) { message.error(error instanceof Error ? error.message : '切换租户失败，请重试'); }
          }}
        />
      ) : tenantName ? (
        <span
          title={tenantName}
          className="hidden sm:flex max-w-52 items-center gap-1.5 rounded-lg px-2 py-1 text-sm text-muted-foreground"
        >
          <GlobalOutlined className="shrink-0 text-primary" />
          <span className="truncate">{tenantName}</span>
        </span>
      ) : null}
      <Dropdown menu={{ items: userMenuItems }} trigger={['click']} placement="bottomRight">
        <button aria-label="账户菜单" className="flex items-center gap-2 rounded-lg px-2 py-1.5 transition hover:bg-muted">
          <Avatar size={28} icon={<UserOutlined />} className="bg-primary/20 text-primary" />
          <span className="hidden sm:inline text-sm text-foreground">{username || '用户'}</span>
        </button>
      </Dropdown>
    </div>
  );

  return (
    <div className={`flex h-[100dvh] flex-col overflow-hidden bg-background ${isAgentChat ? 'portal-chat-layout' : ''}`}>
      <header className="relative z-10 flex min-h-14 flex-wrap gap-2 py-2 flex-shrink-0 items-center justify-between border-b border-border/40 bg-card/90 px-4 shadow-[0_1px_12px_rgba(15,23,42,0.04)] backdrop-blur-sm sm:px-6">
        <button
          aria-label="智能体平台"
          onClick={() => navigate('/portal')}
          className="flex items-center gap-2.5 cursor-pointer"
        >
          <BrandLogo className="h-6 w-6" />
          <h1 className="text-sm font-bold tracking-tight text-foreground">智能体平台</h1>
        </button>

        {navigation}
      </header>

      <main className="flex min-h-0 flex-1 flex-col overflow-hidden bg-background">
        <Outlet context={{ navigation } satisfies PortalOutletContext} />
      </main>

      <Modal
        open={skinOpen}
        onCancel={() => setSkinOpen(false)}
        footer={null}
        title="外观与主题"
        width={340}
      >
        <SkinPickerContent />
      </Modal>
    </div>
  );
}
