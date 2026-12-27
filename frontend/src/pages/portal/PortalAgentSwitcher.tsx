import { useEffect, useState } from 'react';
import { CheckOutlined, DownOutlined, LoadingOutlined } from '@ant-design/icons';
import { Dropdown, type MenuProps } from 'antd';
import { portalApi } from '@/lib/api';
import { getAgentIcon } from '@/lib/agent-icons';
import type { PortalAgent } from '@/lib/types';

interface Props {
  agentId: string;
  agentName?: string;
  disabled: boolean;
  onSelect: (id: string) => void;
}

export default function PortalAgentSwitcher({ agentId, agentName, disabled, onSelect }: Props) {
  const [open, setOpen] = useState(false);
  const [agents, setAgents] = useState<PortalAgent[] | 'error' | null>(null);

  useEffect(() => {
    if (!open) return;
    let active = true;
    portalApi.listAgents().then((items) => {
      if (active) setAgents(items);
    }).catch(() => {
      if (active) setAgents('error');
    });
    return () => { active = false; };
  }, [open]);

  let items: MenuProps['items'];
  if (agents === null) {
    items = [{ key: 'loading', disabled: true, icon: <LoadingOutlined />, label: '正在加载智能体' }];
  } else if (agents === 'error') {
    items = [{ key: 'error', disabled: true, label: '加载失败，请重新打开菜单' }];
  } else if (agents.length === 0) {
    items = [{ key: 'empty', disabled: true, label: '暂无可用的智能体' }];
  } else {
    items = agents.map(({ id, name, icon }) => ({
      key: id,
      icon: getAgentIcon(icon, 'text-black dark:text-white', 16),
      label: <span className="flex min-w-0 items-center gap-2">
        <span className="min-w-0 flex-1 truncate" title={name}>{name}</span>
        {id === agentId && <CheckOutlined aria-hidden="true" className="shrink-0 text-black dark:text-white" />}
      </span>,
    }));
  }

  return (
    <Dropdown
      autoFocus
      trigger={['click']}
      open={open && !disabled}
      disabled={disabled}
      onOpenChange={(nextOpen) => {
        if (nextOpen) setAgents(null);
        setOpen(nextOpen);
      }}
      classNames={{ root: 'portal-agent-switcher-menu' }}
      menu={{
        items,
        selectable: true,
        selectedKeys: [agentId],
        onClick: ({ key }) => {
          setOpen(false);
          if (key !== agentId) onSelect(key);
        },
      }}
    >
      <button
        type="button"
        className="portal-agent-switcher"
        aria-label={agentName ? `切换智能体：${agentName}` : '切换智能体'}
        aria-haspopup="menu"
        aria-expanded={open && !disabled}
        disabled={disabled}
      >
        <span className="truncate">{agentName || '选择智能体'}</span>
        <DownOutlined aria-hidden="true" className="shrink-0 text-[10px] text-muted-foreground" />
      </button>
    </Dropdown>
  );
}
