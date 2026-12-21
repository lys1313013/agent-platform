import { useCallback, useEffect, useState } from 'react';
import { App, Button, Card, Form, Input, Popconfirm, Select, Table } from 'antd';
import { knowledgeApi, type DatasetGrant, type TenantUser } from '@/lib/api';
import { errorMessage } from '@/lib/errors';

export default function DatasetPermissions({ tenantId, users }: { tenantId: string; users: TenantUser[] }) {
  const { message } = App.useApp();
  const [form] = Form.useForm();
  const [grants, setGrants] = useState<DatasetGrant[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const load = useCallback(async () => {
    setLoading(true);
    try { setGrants(await knowledgeApi.grants(tenantId)); }
    catch (err) { message.error(errorMessage(err, '数据集授权加载失败')); }
    finally { setLoading(false); }
  }, [message, tenantId]);
  useEffect(() => { void load(); }, [load]);
  const change = async (datasetId: string, userId?: string) => {
    if (busy) return;
    setBusy(userId ? 'assign' : 'remove:' + datasetId);
    try {
      if (userId) {
        await knowledgeApi.assign({ tenant_id: tenantId, user_id: userId, dataset_id: datasetId });
        form.resetFields();
      } else await knowledgeApi.revoke(tenantId, datasetId);
      await load();
    } catch (err) { message.error(errorMessage(err, '更新授权失败')); }
    finally { setBusy(null); }
  };
  return (
    <Card className="mt-6" title="RAGFlow 数据集授权" size="small">
      <p className="mb-3 text-muted-foreground">请核对数据集归属。成员创建知识库时将使用一次授权，已绑定的数据集不会在此列出。</p>
      <Form form={form} layout="inline" className="mb-3 gap-y-2" onFinish={v => change(v.dataset, v.user)}>
        <Form.Item name="user" rules={[{ required: true, message: '请选择成员' }]}>
          <Select style={{ width: 170 }} placeholder="选择成员" showSearch optionFilterProp="label"
            options={users.filter(u => u.is_active).map(u => ({ label: u.username, value: u.id }))} />
        </Form.Item>
        <Form.Item name="dataset" rules={[{ required: true, pattern: /^[a-zA-Z0-9_-]+$/, message: '请输入有效的数据集 ID' }]}>
          <Input maxLength={256} placeholder="RAGFlow 数据集 ID" />
        </Form.Item>
        <Button htmlType="submit" loading={busy === 'assign'} disabled={!!busy}>授权</Button>
      </Form>
      <Table<DatasetGrant> size="small" loading={loading} dataSource={grants} rowKey="dataset_id" columns={[
        { title: '成员', render: (_, g) => users.find(u => u.id === g.user_id)?.username || '—' },
        { title: '待绑定数据集', dataIndex: 'dataset_id', ellipsis: true },
        { title: '操作', render: (_, g) => (
          <Popconfirm title="撤销该授权？" okButtonProps={{ loading: busy === 'remove:' + g.dataset_id }}
            onConfirm={() => change(g.dataset_id)}>
            <Button type="link" danger disabled={!!busy}>撤销</Button>
          </Popconfirm>
        ) },
      ]} />
    </Card>
  );
}
