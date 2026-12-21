import { useCallback, useEffect, useState } from 'react';
import { Link, Navigate } from 'react-router-dom';
import { App, Button, Card, Input, Popconfirm, Space, Table, Tag, Typography } from 'antd';
import { TeamOutlined, UserAddOutlined } from '@ant-design/icons';
import { tenantsApi, type TenantUser } from '@/lib/api';
import { useAuthStore } from '@/stores/authStore';
import { errorMessage } from '@/lib/errors';

export default function TenantMembersPage() {
  const { tenantId, permissions } = useAuthStore();
  return tenantId && permissions.includes('members.manage')
    ? <Members key={tenantId} tenantId={tenantId} />
    : <Navigate to="/" replace />;
}

function Members({ tenantId }: { tenantId: string }) {
  const { message } = App.useApp();
  const [users, setUsers] = useState<TenantUser[]>([]);
  const [username, setUsername] = useState('');
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const load = useCallback(async () => {
    setLoading(true);
    try { setUsers(await tenantsApi.listUsers(tenantId)); }
    catch (error) { message.error(errorMessage(error, '成员加载失败')); }
    finally { setLoading(false); }
  }, [tenantId, message]);
  useEffect(() => { void load(); }, [load]);

  const change = async (id?: string) => {
    if (busy || (!id && !username.trim())) return;
    setBusy(id ?? 'add');
    try {
      if (id) await tenantsApi.removeUser(tenantId, id);
      else await tenantsApi.addMember(tenantId, username.trim());
      if (!id) setUsername('');
      message.success(id ? '成员已移除' : '成员已添加');
      await load();
    } catch (error) { message.error(errorMessage(error, '成员更新失败')); }
    finally { setBusy(null); }
  };
  return (
    <div className="flex-1 overflow-auto p-5 lg:p-7">
      <div className="mb-5 flex flex-wrap items-center justify-between gap-4">
        <div>
          <Typography.Title level={3}><TeamOutlined className="text-primary" /> 租户成员</Typography.Title>
          <Typography.Text type="secondary">添加已注册的账号。租户管理员由超级管理员任免。</Typography.Text>
        </div>
        <Space.Compact>
          <Input aria-label="用户名" placeholder="输入完整用户名" value={username} onChange={e => setUsername(e.target.value)}
            maxLength={64} onPressEnter={() => void change()} disabled={!!busy} />
          <Button type="primary" icon={<UserAddOutlined />} disabled={!username.trim() || !!busy}
            loading={busy === 'add'} onClick={() => void change()}>添加成员</Button>
        </Space.Compact>
      </div>
      <Card>
        <Table<TenantUser> rowKey="id" loading={loading} dataSource={users} scroll={{ x: 600 }}
          columns={[
            { title: '用户名', dataIndex: 'username' },
            { title: '显示名称', render: (_, user) => user.display_name || '—' },
            { title: '租户角色', render: (_, user) => user.role === 'admin' ? <Tag color="blue">租户管理员</Tag> : '普通成员' },
            { title: '账号状态', render: (_, user) => user.is_active ? '正常' : '已停用' },
            { title: '资源', render: (_, user) => <Link to={'/governance?owner=' + user.id}>查看运行状态</Link> },
            { title: '操作', render: (_, user) => user.role === 'member' && (
              <Popconfirm title={`移除 ${user.username}？`} description="个人连接和定时任务将暂停，渠道绑定会解除，个人资源将停止向本租户共享。"
                okButtonProps={{ loading: busy === user.id }} onConfirm={() => change(user.id)}>
                <Button danger type="link" disabled={!!busy}>移除</Button>
              </Popconfirm>
            ) },
          ]} />
      </Card>
    </div>
  );
}
