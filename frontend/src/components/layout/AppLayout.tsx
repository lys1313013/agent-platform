import { tenantSwitched } from '@/lib/auth';
import { useMediaQuery } from '@/hooks/useMediaQuery';
import { confirmDiscardChanges, clearUnsavedChanges } from '@/hooks/useUnsavedChanges';
import { useCallback, useEffect, useState, type ReactNode } from 'react';
import { Link, NavLink, Outlet, useLocation, useNavigate } from 'react-router-dom';
import { useAuthStore } from '@/stores/authStore';
import {
  LogoutOutlined,
  RobotOutlined,
  BarChartOutlined,
  LineChartOutlined,
  DashboardOutlined,
  BulbOutlined,
  ThunderboltOutlined,
  SettingOutlined,
  UserOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  ApiOutlined,
  ApartmentOutlined,
  CloudServerOutlined,
  DatabaseOutlined,
  GlobalOutlined,
  IdcardOutlined,
  ClockCircleOutlined,
  UsergroupAddOutlined,
  TeamOutlined,
  FolderOpenOutlined,
  MessageOutlined,
  SearchOutlined,
  SmileOutlined,
  RightOutlined,
  BgColorsOutlined,
  HistoryOutlined,
  SafetyCertificateOutlined,
} from '@ant-design/icons';
import { Dropdown, Avatar, Select, Modal, Drawer, App } from 'antd';
import type { MenuProps } from 'antd';
import { cn } from '@/lib/utils';
import { settingsApi } from '@/lib/api';
import { SkinPickerContent } from '@/components/SkinPicker';
import BrandLogo from '@/components/BrandLogo';
import PetWidget from '@/components/pet/PetWidget';
import VirtualCursor from '@/components/ui-agent/VirtualCursor';
import { registerNavigate, startUiActionRunner } from '@/lib/uiActions/runner';
import { frontendActionRegistry } from '@/lib/uiActions/registry';
import { captureScreenshot, snapshotEngine } from '@/lib/uiActions/snapshot';

export default function AppLayout() {
  const { logout, role, permissions, username, tenantName } = useAuthStore();
  const isMobile = useMediaQuery('(max-width: 1023px)');
  const [sidebarOpen, setSidebarOpen] = useState(() => window.matchMedia('(min-width: 1280px)').matches);
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const { message } = App.useApp();
  const [skinOpen, setSkinOpen] = useState(false);
  const [tenantOptions, setTenantOptions] = useState<Array<{
    id: string;
    name: string;
    is_active: boolean;
    is_current: boolean;
    tenant_role: 'admin' | 'member';
  }>>([]);
  const location = useLocation();
  const navigate = useNavigate();

  const isAdmin = permissions.includes('members.manage');
  const activeMember = permissions.includes('resources.own');
  const [switching, setSwitching] = useState(false);
  const isSuperAdmin = role === 'superadmin';

  useEffect(() => {
    // A platform operator may change their own memberships without navigating.
    let current = true;
    settingsApi.listTenants().then(options => {
      if (current) setTenantOptions(options);
    }).catch(() => {
      if (current) setTenantOptions([]);
    });
    return () => { current = false; };
  }, [permissions]);

  // ---- 页内浏览器操作（docs/22-浏览器页面自动化）----
  // 启动 runner + 快照引擎 observer + 注册 router.navigate + 注册全局导航动作（nav.goto_*）
  useEffect(() => {
    registerNavigate((path) => navigate(path));
    const stopRunner = startUiActionRunner();
    const stopObserver = snapshotEngine.startObserver();
    // dev 调试钩子：token 基准回归与快照排查用
    if (import.meta.env.DEV) {
      (window as unknown as Record<string, unknown>).__uiDebug = {
        snapshotEngine,
        frontendActionRegistry,
        captureScreenshot,
      };
    }

    const NAV_TARGETS: Array<{ name: string; path: string; desc: string }> = [
      { name: 'nav.goto_chat', path: '/chat', desc: '跳转到会话聊天页' },
      { name: 'nav.goto_agents', path: '/agents', desc: '跳转到智能体管理页' },
      { name: 'nav.goto_knowledge', path: '/knowledge', desc: '跳转到知识库页' },
      { name: 'nav.goto_mcp', path: '/mcp-servers', desc: '跳转到 MCP 服务配置页' },
      { name: 'nav.goto_skills', path: '/skills', desc: '跳转到技能页' },
      { name: 'nav.goto_cron', path: '/cron-jobs', desc: '跳转到定时任务页' },
      { name: 'nav.goto_pets', path: '/pets', desc: '跳转到宠物页' },
      { name: 'nav.goto_settings', path: '/settings', desc: '跳转到设置页' },
    ];
    const unregisters = NAV_TARGETS.map((t) =>
      frontendActionRegistry.register({
        name: t.name,
        description: t.desc,
        risk: 'read',
        handler: async () => {
          navigate(t.path);
          return { navigated_to: t.path };
        },
        anchorSelector: `a[href="${t.path}"]`,
      }),
    );

    return () => {
      stopRunner();
      stopObserver();
      unregisters.forEach((u) => u());
    };
  }, [navigate]);

  // 路由变化 → 作废全部 @eN ref（snapshot_version 递增）
  const pathname = location.pathname;
  useEffect(() => {
    snapshotEngine.invalidate();
    setMobileNavOpen(false);
  }, [pathname]);

  interface NavItem {
    label: string;
    path?: string;
    icon?: ReactNode;
    /** 仅精确匹配该路径（用于有同级子路由的列表项，避免子路由高亮父项） */
    exact?: boolean;
    children?: NavItem[];
  }
  interface NavGroup {
    key: string;
    label: string;
    items: NavItem[];
  }

  const navGroups: NavGroup[] = [
    {
      key: 'overview',
      label: '概览',
      items: [
        { path: '/dashboard', icon: <DashboardOutlined />, label: '仪表盘' },
        { path: '/usage', icon: <BarChartOutlined />, label: '用量统计' },
        { path: '/observability', icon: <LineChartOutlined />, label: '运行观测' },
        { path: '/execution-traces', icon: <ApartmentOutlined />, label: '执行追踪' },
      ],
    },
    {
      key: 'agents',
      label: '智能体',
      items: [
        { path: '/agents', icon: <RobotOutlined />, label: '智能体' },
        { path: '/rooms', icon: <MessageOutlined />, label: '聊天室' },
        { path: '/skills', icon: <ThunderboltOutlined />, label: '技能' },
        { path: '/memory', icon: <BulbOutlined />, label: '记忆' },
        { path: '/pets', icon: <SmileOutlined />, label: '宠物' },
        {
          label: '定时任务',
          icon: <ClockCircleOutlined />,
          children: [
            { path: '/cron-jobs', icon: <ClockCircleOutlined />, label: '任务列表', exact: true },
            { path: '/cron-jobs/runs', icon: <HistoryOutlined />, label: '执行记录' },
          ],
        },
      ],
    },
    {
      key: 'resources',
      label: '资源与集成',
      items: [
        { path: '/channels', icon: <MessageOutlined />, label: '渠道管理' },
        {
          label: '知识库',
          icon: <DatabaseOutlined />,
          children: [
            { path: '/knowledge-graph', icon: <ApartmentOutlined />, label: '知识图谱' },
            { path: '/knowledge', icon: <DatabaseOutlined />, label: 'RAGFlow 知识库' },
          ],
        },
        { path: '/mcp-servers', icon: <CloudServerOutlined />, label: 'MCP 服务' },
        { path: '/remote-tools', icon: <GlobalOutlined />, label: '远程工具' },
        { path: '/workspaces', icon: <FolderOpenOutlined />, label: '工作区文件' },
      ],
    },
    ...(isAdmin ? [{
      key: 'tenant',
      label: '租户管理',
      items: [
        { path: '/governance', icon: <SafetyCertificateOutlined />, label: '租户治理' },
        { path: '/members', icon: <TeamOutlined />, label: '租户成员' },
        { path: '/models', icon: <ApiOutlined />, label: '模型管理' },
      ],
    }] : []),
    ...(isSuperAdmin ? [{
      key: 'system',
      label: '平台管理',
      items: [
        { path: '/platform', icon: <DashboardOutlined />, label: '平台概况与审计' },
        { path: '/tenants', icon: <UsergroupAddOutlined />, label: '租户管理' },
        { path: '/users', icon: <TeamOutlined />, label: '用户管理' },
        { path: '/system-config', icon: <SettingOutlined />, label: '系统配置' },
        { path: '/web-tools', icon: <SearchOutlined />, label: 'Web 工具' },
      ],
    }] : []),
    {
      key: 'personal',
      label: '个人',
      items: [
        { path: '/portrait', icon: <IdcardOutlined />, label: '个人画像' },
        { path: '/local-browsers', icon: <SettingOutlined />, label: '本地浏览器' },
        { path: '/settings', icon: <SettingOutlined />, label: '设置' },
      ],
    },
  ].filter(group => activeMember || group.key === 'system');

  // 精确匹配或按路径段前缀匹配，避免 /knowledge 误匹配 /knowledge-graph
  const isPathActive = (path: string, exact?: boolean) => {
    if (!path) return false;
    if (path === '/') return location.pathname === '/';
    if (exact) return location.pathname === path;
    return location.pathname === path || location.pathname.startsWith(`${path}/`);
  };

  const isItemActive = (item: NavItem) => {
    if (item.path) {
      return isPathActive(item.path, item.exact);
    }
    return item.children?.some((child) => isPathActive(child.path ?? '', child.exact)) ?? false;
  };

  const platformPage = isSuperAdmin && navGroups.some(group => group.key === 'system' && group.items.some(isItemActive));
  const activeGroupKey =
    navGroups.find((group) => group.items.some(isItemActive))?.key ?? navGroups[0]?.key ?? '';

  const [collapsedGroups, setCollapsedGroups] = useState<Record<string, boolean>>(() => {
    try {
      const saved = localStorage.getItem('nav-collapsed-groups');
      if (saved) return JSON.parse(saved) as Record<string, boolean>;
    } catch {}
    return Object.fromEntries(
      navGroups.filter((group) => group.key !== activeGroupKey).map((group) => [group.key, true]),
    );
  });

  useEffect(() => {
    setCollapsedGroups((prev) => {
      if (!prev[activeGroupKey]) return prev;
      const next = { ...prev, [activeGroupKey]: false };
      localStorage.setItem('nav-collapsed-groups', JSON.stringify(next));
      return next;
    });
  }, [activeGroupKey]);

  const toggleGroup = useCallback((key: string) => {
    setCollapsedGroups((prev) => {
      const next = { ...prev, [key]: !prev[key] };
      localStorage.setItem('nav-collapsed-groups', JSON.stringify(next));
      return next;
    });
  }, []);

  const [collapsedSubmenus, setCollapsedSubmenus] = useState<Record<string, boolean>>(() => {
    try {
      const saved = localStorage.getItem('nav-collapsed-submenus');
      if (saved) return JSON.parse(saved) as Record<string, boolean>;
    } catch {}
    return {};
  });

  const toggleSubmenu = useCallback((label: string) => {
    setCollapsedSubmenus((prev) => {
      const next = { ...prev, [label]: !prev[label] };
      localStorage.setItem('nav-collapsed-submenus', JSON.stringify(next));
      return next;
    });
  }, []);

  const isSubmenuExpanded = (item: NavItem) => {
    const saved = collapsedSubmenus[item.label];
    return saved === undefined ? isItemActive(item) : !saved;
  };

  const userMenuItems: MenuProps['items'] = [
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

  const sidebar = ((sidebarOpen || isMobile) ? (
          <aside className="flex h-full w-full lg:w-56 flex-shrink-0 flex-col bg-muted dark:bg-card">
            <nav className="flex-1 overflow-y-auto py-2 px-2">
              {navGroups.map((group) => {
                const isCollapsed = !!collapsedGroups[group.key];
                return (
                  <div key={group.key} className="mb-1">
                    <button
                      aria-expanded={!isCollapsed}
                      onClick={() => toggleGroup(group.key)}
                      className="flex w-full items-center justify-between rounded-lg px-3 pt-2.5 pb-1.5 text-xs font-semibold text-muted-foreground transition hover:text-foreground"
                    >
                      <span>{group.label}</span>
                      <RightOutlined
                        className={cn(
                          'text-[10px] transition-transform duration-200',
                          !isCollapsed && 'rotate-90',
                        )}
                      />
                    </button>
                    <div
                      style={{ display: isCollapsed ? 'none' : undefined }}
                      className={cn(
                        'grid',
                        isCollapsed ? 'grid-rows-[0fr]' : 'grid-rows-[1fr]',
                      )}
                    >
                      <div className="overflow-hidden">
                        {group.items.map((item) => {
                          if (item.children && item.children.length) {
                            const expanded = isSubmenuExpanded(item);
                            const active = isItemActive(item);
                            return (
                              <div key={item.label} className="mb-0.5">
                                <button
                                  aria-expanded={expanded}
                                  onClick={() => toggleSubmenu(item.label)}
                                  className="group relative flex w-full items-center gap-3 rounded-lg px-3 py-2.5 text-sm transition-all hover:bg-muted/50 hover:text-foreground"
                                  aria-label={item.label} title={item.label}
                                >
                                  {active && (
                                    <div className="absolute left-0 top-1/2 -translate-y-1/2 h-5 w-[3px] rounded-r-full bg-primary" />
                                  )}
                                  <span
                                    className={cn(
                                      'text-base transition',
                                      active && 'text-primary',
                                    )}
                                  >
                                    {item.icon}
                                  </span>
                                  <span className="flex-1 text-left">{item.label}</span>
                                  <RightOutlined
                                    className={cn(
                                      'text-[10px] transition-transform duration-200',
                                      expanded && 'rotate-90',
                                    )}
                                  />
                                </button>
                                <div
                                  style={{ display: expanded ? undefined : 'none' }}
                                  className={cn(
                                    'grid',
                                    expanded ? 'grid-rows-[1fr]' : 'grid-rows-[0fr]',
                                  )}
                                >
                                  <div className="overflow-hidden">
                                    {item.children.map((child) => {
                                      const childActive = isPathActive(child.path ?? '', child.exact);

                                      return (
                                        <NavLink
                                          key={child.path}
                                          to={child.path ?? '#'}
                                          className={cn(
                                            'group relative flex items-center gap-3 rounded-lg py-2.5 pl-9 pr-3 text-sm transition-all',
                                            childActive
                                              ? 'bg-muted text-foreground font-medium'
                                              : 'text-muted-foreground hover:bg-muted/50 hover:text-foreground',
                                          )}
                                        >
                                          {childActive && (
                                            <div className="absolute left-0 top-1/2 -translate-y-1/2 h-5 w-[3px] rounded-r-full bg-primary" />
                                          )}
                                          <span
                                            className={cn(
                                              'text-sm transition',
                                              childActive && 'text-primary',
                                            )}
                                          >
                                            {child.icon}
                                          </span>
                                          <span>{child.label}</span>
                                        </NavLink>
                                      );
                                    })}
                                  </div>
                                </div>
                              </div>
                            );
                          }

                          const isActive = isPathActive(item.path ?? '', item.exact);

                          return (
                            <NavLink
                              key={item.path}
                              to={item.path ?? '#'}
                              className={cn(
                                'group relative flex items-center gap-3 rounded-lg px-3 py-2.5 text-sm transition-all',
                                isActive
                                  ? 'bg-muted text-foreground font-medium'
                                  : 'text-muted-foreground hover:bg-muted/50 hover:text-foreground',
                              )}
                            >
                              {isActive && (
                                <div className="absolute left-0 top-1/2 -translate-y-1/2 h-5 w-[3px] rounded-r-full bg-primary" />
                              )}
                              <span
                                className={cn(
                                  'text-base transition',
                                  isActive && 'text-primary',
                                )}
                              >
                                {item.icon}
                              </span>
                              <span>{item.label}</span>
                            </NavLink>
                          );
                        })}
                      </div>
                    </div>
                  </div>
                );
              })}
            </nav>
            <div className="flex justify-center p-2">
              <button
                onClick={() => isMobile ? setMobileNavOpen(false) : setSidebarOpen(false)}
                className="flex h-8 w-8 items-center justify-center rounded-lg text-muted-foreground transition hover:bg-muted hover:text-foreground"
                aria-label="折叠侧边栏" title="折叠侧边栏"
              >
                <MenuFoldOutlined />
              </button>
            </div>
          </aside>
        ) : (
          <aside className="flex w-12 flex-shrink-0 flex-col items-center gap-1 overflow-y-auto bg-muted py-2 dark:bg-card">
            {navGroups.map((group) => (
              <div key={group.key} className="mt-2 flex w-full flex-col items-center gap-1 first:mt-0">
                {group.items
                  .flatMap((item) =>
                    item.children && item.children.length ? item.children : [item],
                  )
                  .map((item) => {
                    const isActive = isPathActive(item.path ?? '', item.exact);

                    return (
                      <NavLink
                        key={item.path}
                        to={item.path ?? '#'}
                        className={cn(
                          'flex h-9 w-9 items-center justify-center rounded-lg text-base transition',
                          isActive
                            ? 'bg-muted text-primary'
                            : 'text-muted-foreground hover:bg-muted/50 hover:text-foreground',
                        )}
                        aria-label={item.label} title={item.label}
                      >
                        {item.icon}
                      </NavLink>
                    );
                  })}
              </div>
            ))}
            <div className="flex-1" />
            <button
              onClick={() => setSidebarOpen(true)}
              className="flex h-9 w-9 items-center justify-center rounded-lg text-muted-foreground transition hover:bg-muted hover:text-foreground"
              aria-label="展开侧边栏" title="展开侧边栏"
            >
              <MenuUnfoldOutlined />
            </button>
          </aside>
        ));

  return (
    <div className="flex h-[100dvh] flex-col overflow-hidden bg-background">
      <a className="skip-link" href="#main-content">跳到主要内容</a>
      {/* Top header — full width */}
      <header className="flex h-14 flex-shrink-0 items-center justify-between bg-muted px-3 sm:px-5 dark:bg-card">
        <div className="flex min-w-0 items-center gap-2.5">
          {isMobile && <button aria-label="打开导航" aria-expanded={mobileNavOpen} onClick={() => setMobileNavOpen(true)} className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg hover:bg-muted"><MenuUnfoldOutlined /></button>}
          <Link to="/" title="返回首页" className="flex min-w-0 items-center gap-2.5">
            <BrandLogo className="h-6 w-6 shrink-0" />
            <h1 className="truncate text-sm font-bold tracking-tight text-foreground">智能体平台</h1>
          </Link>
        </div>

        <div className="flex items-center gap-2">
          {tenantOptions.length > 1 || (!activeMember && tenantOptions.length > 0) ? (
            <Select
              aria-label="当前租户"
              loading={switching} disabled={switching} placeholder="切换租户"
              size="small"
              className="w-28 sm:w-40"
              value={tenantOptions.find((tenant) => tenant.is_current)?.id}
              options={tenantOptions
                .filter((tenant) => tenant.is_active)
                .map((tenant) => ({ value: tenant.id, label: tenant.name + (tenant.tenant_role === 'admin' ? ' · 管理员' : ' · 成员') }))}
              onChange={async (tenantId) => {
                if (switching || !confirmDiscardChanges()) return;
                setSwitching(true);
                try { await settingsApi.switchTenant(tenantId); tenantSwitched(); clearUnsavedChanges(); window.location.reload(); }
                catch (error) { message.error(error instanceof Error ? error.message : '切换租户失败，请重试'); }
                finally { setSwitching(false); }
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
      </header>

      {/* Below header: sidebar + content */}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        {/* Sidebar */}
        {!isMobile && sidebar}
        <Drawer title="导航" placement="left" size={280} open={isMobile && mobileNavOpen} onClose={() => setMobileNavOpen(false)} styles={{ body: { padding: 0 } }}>
          {sidebar}
        </Drawer>

        {/* Main content */}
        <main id="main-content" tabIndex={-1} className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-background">
          {activeMember || platformPage
            ? <Outlet />
            : <div className="p-8" role="status">当前租户不可用，请切换租户或联系管理员。</div>}
        </main>
      </div>
      {activeMember && <PetWidget />}
      <VirtualCursor />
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
