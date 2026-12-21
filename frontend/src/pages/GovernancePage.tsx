import { useCallback, useEffect, useState } from 'react';
import { Link, Navigate, useSearchParams } from 'react-router-dom';
import { Alert, App, Button, Card, Form, Input, InputNumber, Modal, Select, Space, Spin, Switch, Table, Tabs, Tag, Typography } from 'antd';
import { SafetyCertificateOutlined } from '@ant-design/icons';
import { useAuthStore } from '@/stores/authStore';
import { modelsApi } from '@/lib/api';
import { errorMessage } from '@/lib/errors';
import {
  governanceApi, resourceNames, type GovernedResource, type ResourceKind,
  type TenantLimits, type TenantUsage, type AuditItem, type PlatformUsage,
} from '@/lib/api/governance';

const { Text } = Typography;

function useData<T>(fetch: () => Promise<T>) {
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [value, setValue] = useState<T>();
  const [revision, reload] = useState(0);
  useEffect(() => {
    let active = true;
    setLoading(true);
    setError('');
    setValue(undefined);
    fetch().then(data => { if (active) setValue(data); })
      .catch(e => { if (active) setError(errorMessage(e, '加载失败')); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [fetch, revision]);
  const refresh = () => reload(n => n + 1);
  return {
    value, loading, refresh,
    alert: error && <Alert type="error" title={error} showIcon action={<Button onClick={refresh}>重试</Button>} />,
  };
}

function LimitsForm({ data, reload }: { data: TenantUsage; reload: () => void }) {
  const { message } = App.useApp();
  const [busy, setBusy] = useState(false);
  const models = useData(modelsApi.list);
  const save = async (values: TenantLimits) => {
    if (busy) return;
    setBusy(true);
    try {
      await governanceApi.setLimits({
        monthly_token_limit: values.monthly_token_limit ?? null,
        active_job_limit: values.active_job_limit ?? null,
        agent_api_enabled: values.agent_api_enabled,
        ...(models.value ? { title_model_id: values.title_model_id ?? null } : {}),
      });
      message.success('已保存租户设置');
      reload();
    } catch (e) {
      message.error(errorMessage(e, '保存失败'));
    } finally {
      setBusy(false);
    }
  };
  return (
    <Card className="max-w-3xl">
      <Form<TenantLimits> layout="vertical" initialValues={data} onFinish={save}>
        <Form.Item name="monthly_token_limit" label={'每月模型 Token 上限 · 已使用 ' + data.monthly_tokens.toLocaleString()}
          extra="按 UTC 自然月计算，达到上限后停止新请求。并发请求可能使实际用量超过上限。">
          <InputNumber className="!w-full" min={0} precision={0} max={Number.MAX_SAFE_INTEGER} placeholder="不限制" />
        </Form.Item>
        <Form.Item name="active_job_limit" label={'启用任务上限 · 已启用 ' + data.active_jobs + ' 个'}
          extra="留空表示不限制。调低上限不会中断已启用的任务。">
          <InputNumber className="!w-full" min={0} precision={0} max={1_000_000} placeholder="不限制" />
        </Form.Item>
        {models.alert}
        <Form.Item name="title_model_id" label="会话标题生成模型" extra="留空时使用本租户的默认模型。">
          <Select allowClear placeholder="使用租户默认模型" loading={models.loading} disabled={!models.value}
            options={models.value?.map(m => ({ value: m.id, label: m.provider ? m.name + ' · ' + m.provider : m.name }))} />
        </Form.Item>
        <Form.Item name="agent_api_enabled" label="允许发布和调用智能体 API" valuePropName="checked"
          extra="关闭后，本租户已有的 API 版本也将暂停对外服务。">
          <Switch />
        </Form.Item>
        <Button type="primary" htmlType="submit" loading={busy}>保存设置</Button>
      </Form>
    </Card>
  );
}

function LimitsTab() {
  const { value, loading, alert, refresh } = useData(governanceApi.usage);
  return <>{alert}<Spin spinning={loading}>{value ? <LimitsForm data={value} reload={refresh} /> : <div className="h-36" />}</Spin></>;
}

function ResourcesTab() {
  const [params, setParams] = useSearchParams();
  const owner = params.get('owner') || undefined;
  const [kind, setKind] = useState<ResourceKind>();
  const [page, setPage] = useState(1);
  const { value, loading, alert, refresh } = useData(useCallback(() => governanceApi.resources(page, kind, owner), [page, kind, owner]));
  const [target, setTarget] = useState<GovernedResource>();
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const { message } = App.useApp();
  const submit = async () => {
    if (!target || busy || !reason.trim()) return;
    setBusy(true);
    try {
      await governanceApi.suspend(target, reason.trim());
      message.success(target.suspended ? '已解除限制' : '已暂停');
      setTarget(undefined);
      refresh();
    } catch (e) { message.error(errorMessage(e, '操作失败')); }
    finally { setBusy(false); }
  };
  return (
    <div className="space-y-4">
      <Space wrap>
        <Select aria-label="资源类型" className="w-48" value={kind} allowClear placeholder="全部资源"
          options={Object.entries(resourceNames).map(([value, label]) => ({ value, label }))}
          onChange={v => { setKind(v); setPage(1); }} />
        {owner && <Tag closable onClose={() => { setParams({}); setPage(1); }}>成员 {owner.slice(0, 8)}</Tag>}
        <Text type="secondary">仅显示运行状态和归属。其他成员的私有名称、内容和凭证均已隐藏。</Text>
      </Space>
      {alert}
      <Table<GovernedResource> rowKey={item => item.kind + item.id} loading={loading} scroll={{ x: 770 }}
        dataSource={value?.items ?? []}
        pagination={{ current: page, pageSize: 20, total: value?.total ?? 0, showSizeChanger: false, onChange: setPage }}
        columns={[
          { title: '类型', render: (_, r) => resourceNames[r.kind] },
          { title: '资源', render: (_, r) => <div>{r.name ?? '私有资源'}<br /><Text type="secondary" copyable={{ text: r.id }}>{r.id.slice(0, 8)}</Text></div> },
          { title: '归属', render: (_, r) => r.tenant_owned ? '租户公共' : r.owner ?? '未确认' },
          { title: '范围', render: (_, r) => r.shared ? '租户共享' : r.tenant_owned ? '原有绑定' : '仅本人' },
          { title: '状态', render: (_, r) => r.suspended ? <Tag color="red">管理暂停</Tag> :
            <Tag color={r.active ? 'green' : undefined}>{r.active ? '已启用' : '未启用'}</Tag> },
          { title: '操作', render: (_, r) => <Button size="small" danger={!r.suspended}
            onClick={() => { setTarget(r); setReason(''); }}>{r.suspended ? '解除限制' : '暂停'}</Button> },
        ]} />
      <Modal title={(target?.suspended ? '解除限制' : '暂停') + ' · ' + (target ? resourceNames[target.kind] : '')}
        open={!!target} onCancel={() => setTarget(undefined)} onOk={submit} confirmLoading={busy}
        okButtonProps={{ disabled: !reason.trim(), danger: !target?.suspended }}>
        <p className="mb-3">{target?.name ?? target?.id}</p>
        <p className="mb-3">{target?.suspended
          ? (target.kind === 'pet' ? '该宠物将恢复展示。' : '解除后需由资源管理者手动启用或重新共享。')
          : '依赖该资源的智能体和任务可能无法继续使用。操作原因将保存在租户审计中。'}</p>
        <Input.TextArea rows={3} maxLength={200} value={reason} onChange={e => setReason(e.target.value)}
          placeholder="填写操作原因，请勿包含密钥或个人信息" />
      </Modal>
    </div>
  );
}

function AuditTab({ platform }: { platform: boolean }) {
  const [page, setPage] = useState(1);
  const [action, setAction] = useState('');
  const { value, alert, loading } = useData(useCallback(() => governanceApi.audit(platform, page, action || undefined), [platform, page, action]));
  return (
    <div className="space-y-4">
      <Input.Search allowClear className="!max-w-md" placeholder="按操作筛选，如 membership.role" onSearch={v => { setAction(v.trim()); setPage(1); }} />
      {alert}
      <Table<AuditItem> rowKey="id" loading={loading} scroll={{ x: 910 }} dataSource={value?.items ?? []}
        pagination={{ current: page, pageSize: 20, total: value?.total ?? 0, showSizeChanger: false, onChange: setPage }}
        columns={[
          { title: '时间', render: (_, row) => new Date(row.created_at).toLocaleString('zh-CN') },
          { title: '操作者', render: (_, row) => row.user_id ? <Text copyable={{ text: row.user_id }}>{row.user_id.slice(0, 8)}</Text> : '系统' },
          { title: '租户', hidden: !platform, render: (_, row) => row.tenant_id ? <Text copyable={{ text: row.tenant_id }}>{row.tenant_id.slice(0, 8)}</Text> : '平台' },
          { title: '操作', dataIndex: 'action' },
          { title: '资源', dataIndex: 'resource', ellipsis: true },
          { title: '详情', render: (_, row) => <span className="break-all">{row.details ? JSON.stringify(row.details) : '—'}</span> },
        ]} />
    </div>
  );
}

function PlatformTab() {
  const { value, loading, alert } = useData(governanceApi.platform);
  return <div className="space-y-4">
    <Text type="secondary">用量按执行租户统计，仅计入启用租户记账后有明确归属的调用。月份按 UTC 划分。</Text>
    {alert}
    <Table<PlatformUsage> loading={loading} rowKey="id" dataSource={value ?? []} scroll={{ x: 730 }}
      columns={[
        { title: '租户', dataIndex: 'name' },
        { title: '状态', render: (_, r) => r.is_active ? <Tag color="green">已启用</Tag> : <Tag>已停用</Tag> },
        { title: '有效管理员', render: (_, r) => r.admins || <Tag color="orange">尚未指定</Tag> },
        { title: '本月模型请求', render: (_, r) => Number(r.requests).toLocaleString() },
        { title: '本月 Token', render: (_, r) => Number(r.tokens).toLocaleString() },
        { title: '操作', render: (_, r) => <Link to={'/tenants?members=' + r.id}>管理成员</Link> },
      ]} />
  </div>;
}

export default function GovernancePage({ platform = false }: { platform?: boolean }) {
  const { permissions, tenantId, tenantName } = useAuthStore();
  if (!permissions.includes(platform ? 'platform.manage' : 'resources.manage')) return <Navigate to="/" replace />;
  return (
    <div className="flex-1 overflow-y-auto">
      <div className="page-content">
        <h1 className="mb-2 flex items-center gap-2 text-2xl font-bold"><SafetyCertificateOutlined className="text-primary" />
          {platform ? '平台概况与审计' : '租户治理'}</h1>
        <Text type="secondary">{platform ? '查看各租户的管理员配置、模型用量和平台操作记录' : tenantName}</Text>
        <Tabs key={platform ? 'platform' : tenantId} destroyOnHidden className="mt-4" items={[
          ...(platform ? [{ key: 'overview', label: '平台概况', children: <PlatformTab /> }] : [
            { key: 'resources', label: '运行资源', children: <ResourcesTab /> },
            { key: 'limits', label: '用量与限额', children: <LimitsTab /> },
          ]),
          { key: 'audit', label: '审计记录', children: <AuditTab platform={platform} /> },
        ]} />
      </div>
    </div>
  );
}
