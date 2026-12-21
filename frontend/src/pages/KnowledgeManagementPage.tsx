import { ResourceFilter, ResourceScope } from '@/components/ResourceScope';
import { matchesScope, resourceScope } from '@/lib/resourceScope';
import { errorMessage, isFormValidationError } from '@/lib/errors';
import { useState, useEffect, useCallback } from 'react';
import {
  DatabaseOutlined,
  PlusOutlined,
  EditOutlined,
  DeleteOutlined,
  ApiOutlined,
  SearchOutlined,
  LoadingOutlined,
} from '@ant-design/icons';
import {
  Form,
  Input,
  Button,
  Card,
  Typography,
  Spin,
  App,
  Modal,
  Tag,
  Popconfirm,
  Space,
  Switch,
  Empty,
  Tooltip,
  Slider,
  InputNumber,
  Alert,
  Divider,
  Select,
} from 'antd';
import { knowledgeApi } from '@/lib/api';
import type { KnowledgeBase, RetrievalRecord } from '@/lib/api';
import { useAuthStore } from '@/stores/authStore';
import { Navigate } from 'react-router-dom';
import { cn } from '@/lib/utils';

const { Text } = Typography;
const { TextArea } = Input;

export default function KnowledgeManagementPage() {
  const canUse = useAuthStore((s) => s.permissions.includes('resources.own'));
  return canUse ? <KnowledgeManagementPageContent /> : <Navigate to="/" replace />;
}

function KnowledgeManagementPageContent() {
  const { message } = App.useApp();

  // ---- List state ----
  const [scope, setScope] = useState('all');
  const [allBases, setKnowledgeBases] = useState<KnowledgeBase[]>([]);
  const [loading, setLoading] = useState(true);

  // ---- Edit/Create modal ----
  const [modalOpen, setModalOpen] = useState(false);
  const knowledgeBases = allBases.filter(kb => matchesScope(kb, scope));
  const [editingKb, setEditingKb] = useState<KnowledgeBase | null>(null);
  const [form] = Form.useForm();

  // ---- Retrieval test modal ----
  const [retrievalModalOpen, setRetrievalModalOpen] = useState(false);
  const [retrievalKb, setRetrievalKb] = useState<KnowledgeBase | null>(null);
  const [retrievalForm] = Form.useForm();
  const [retrievalLoading, setRetrievalLoading] = useState(false);
  const [retrievalRecords, setRetrievalRecords] = useState<RetrievalRecord[]>([]);
  const [retrievalError, setRetrievalError] = useState<string | null>(null);
  const [retrievalTimeMs, setRetrievalTimeMs] = useState<number>(0);

  // ---- Data fetching ----
  const fetchData = useCallback(async () => {
    setLoading(true);
    try {
      setKnowledgeBases(await knowledgeApi.list());
    } catch (err) {
      message.error(`加载数据失败：${errorMessage(err)}`);
    } finally {
      setLoading(false);
    }
  }, [message]);

  useEffect(() => { void fetchData(); }, [fetchData]);

  // ---- Modal open/close ----
  const [datasets, setDatasets] = useState<string[]>([]);
  const [datasetsLoading, setDatasetsLoading] = useState(false);
  const openModal = (kb?: KnowledgeBase) => {
    setDatasetsLoading(true);
    knowledgeApi.availableDatasets().then(setDatasets)
      .catch(() => { setDatasets([]); message.error('加载数据集授权失败'); })
      .finally(() => setDatasetsLoading(false));
    if (kb) {
      setEditingKb(kb);
      form.setFieldsValue({
        name: kb.name,
        dataset_id: kb.dataset_id,
        description: kb.description || '',
        is_active: kb.is_active,
        visibility: kb.tenant_owned ? 'public' : kb.visibility,
      });
    } else {
      setEditingKb(null);
      form.resetFields();
      form.setFieldsValue({ is_active: true, visibility: 'private' });
    }
    setModalOpen(true);
  };

  // ---- Save (create or update) ----
  const handleSave = async () => {
    try {
      const values = await form.validateFields();
      const payload = {
        name: values.name,
        dataset_id: values.dataset_id,
        description: values.description || undefined,
        is_active: values.is_active,
        ...resourceScope(values.visibility, !!editingKb),
      };

      if (editingKb) {
        await knowledgeApi.update(editingKb.id, payload);
        message.success('知识库已更新');
      } else {
        await knowledgeApi.create(payload);
        message.success('知识库已创建');
      }
      setModalOpen(false);
      fetchData();
    } catch (err) {
      if (isFormValidationError(err)) return;
      message.error(errorMessage(err, '操作失败'));
    }
  };

  // ---- Delete ----
  const handleDelete = async (id: string) => {
    try {
      await knowledgeApi.delete(id);
      message.success('知识库已删除');
      fetchData();
    } catch (err) {
      message.error(`删除失败：${errorMessage(err)}`);
    }
  };

  // ---- Test connection ----
  // ---- Retrieval test ----
  const openRetrievalModal = (kb: KnowledgeBase) => {
    setRetrievalKb(kb);
    setRetrievalRecords([]);
    setRetrievalError(null);
    setRetrievalTimeMs(0);
    retrievalForm.resetFields();
    retrievalForm.setFieldsValue({ top_k: 5, score_threshold: 0.0 });
    setRetrievalModalOpen(true);
  };

  const handleRetrieval = async () => {
    if (!retrievalKb) return;
    try {
      const values = await retrievalForm.validateFields();
      setRetrievalLoading(true);
      setRetrievalError(null);
      setRetrievalRecords([]);

      const result = await knowledgeApi.retrieval(retrievalKb.id, {
        query: values.query,
        top_k: values.top_k,
        score_threshold: values.score_threshold,
      });

      if (result.success) {
        setRetrievalRecords(result.records);
        setRetrievalTimeMs(result.query_time_ms || 0);
        if (result.records.length === 0) {
          setRetrievalError('未找到相关结果');
        }
      } else {
        setRetrievalError(result.message || '检索失败');
      }
    } catch (err) {
      if (isFormValidationError(err)) return;
      setRetrievalError(errorMessage(err, '检索失败'));
    } finally {
      setRetrievalLoading(false);
    }
  };

  // ---- Rendering ----
  return (
    <div className="flex-1 overflow-y-auto">
      <div className="page-content">
        {/* Header */}
        <div className="mb-6 flex flex-wrap items-start justify-between gap-4">
          <div>
            <h1 className="text-2xl font-bold flex items-center gap-2">
              <DatabaseOutlined className="text-primary" />
              知识库管理
            </h1>
            <Text type="secondary">
              管理 RAGFlow 知识库，为 Agent 提供检索增强生成（RAG）能力
            </Text>
          </div>
          <Button type="primary" icon={<PlusOutlined />} onClick={() => openModal()}>
            添加知识库
          </Button>
        </div>

        {/* Knowledge Base List */}
        <div className="mb-4"><ResourceFilter value={scope} onChange={setScope} /></div>
        {loading ? (
          <div className="py-16 flex items-center justify-center">
            <Spin size="large" />
          </div>
        ) : knowledgeBases.length === 0 ? (
          <Card>
            <Empty description="暂无知识库，请添加以扩展 Agent 的知识检索能力。" image={Empty.PRESENTED_IMAGE_SIMPLE}>
              <Button type="primary" icon={<PlusOutlined />} onClick={() => openModal()}>
                添加知识库
              </Button>
            </Empty>
          </Card>
        ) : (
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            {knowledgeBases.map((kb) => (
              <Card
                key={kb.id}
                className={cn(
                  'transition-all',
                  !kb.is_active && 'opacity-60',
                )}
                title={
                  <div className="flex items-center gap-2">
                    <DatabaseOutlined />
                    <span className="font-semibold">{kb.name}</span>
                    <Tag color={kb.is_active ? 'success' : 'default'}>
                      {kb.is_active ? '已启用' : '已禁用'}
                    </Tag>
                    <Tag color={kb.visibility === 'private' ? 'gold' : 'cyan'}>
                      {kb.tenant_owned ? '租户公共' : kb.visibility === 'private' ? '只有我可见' : '租户内可见'}
                    </Tag>
                  </div>
                }
                extra={
                  <Space size={4}>
                    <Tooltip title="测试连接">
                      <Button
                        type="text"
                        size="small"
                        icon={<ApiOutlined />}
                        onClick={() => openRetrievalModal(kb)}
                      />
                    </Tooltip>
                    <Tooltip title="编辑">
                      <Button
                        type="text"
                        size="small"
                        icon={<EditOutlined />}
                        disabled={!kb.can_edit}
                        onClick={() => openModal(kb)}
                      />
                    </Tooltip>
                    <Popconfirm
                      title="删除知识库？"
                      description="删除后将自动解除与所有 Agent 的绑定。"
                      onConfirm={() => handleDelete(kb.id)}
                      okText="删除"
                      okType="danger"
                      cancelText="取消"
                    >
                      <Tooltip title="删除">
                        <Button type="text" size="small" danger icon={<DeleteOutlined />} disabled={!kb.can_edit} />
                      </Tooltip>
                    </Popconfirm>
                  </Space>
                }
              >
                <div className="space-y-2 text-sm">
                  <div className="flex items-center gap-2">
                    <Text type="secondary" className="w-20 shrink-0">Dataset ID</Text>
                    <Text className="font-mono text-xs truncate" code>
                      {kb.dataset_id || '共享数据集'}
                    </Text>
                  </div>

                  {kb.description && (
                    <div className="flex items-start gap-2">
                      <Text type="secondary" className="w-20 shrink-0">描述</Text>
                      <Text className="text-xs">{kb.description}</Text>
                    </div>
                  )}
                </div>
              </Card>
            ))}
          </div>
        )}

        {/* Create/Edit Modal */}
        <Modal
          title={editingKb ? '编辑知识库' : '添加知识库'}
          open={modalOpen}
          onOk={handleSave}
          onCancel={() => setModalOpen(false)}
          destroyOnHidden
          width={600}
        >
          <Form
            form={form}
            layout="vertical"
            initialValues={{ is_active: true, visibility: 'private' }}
            className="mt-4"
          >
            <Form.Item
              name="name"
              label="名称"
              rules={[{ required: true, message: '请输入知识库名称' }]}
            >
              <Input placeholder="例如：产品手册" />
            </Form.Item>

            <Form.Item
              name="dataset_id"
              label="数据集 ID (Dataset ID)"
              rules={[{ required: true, message: '请输入 RAGFlow 数据集 ID' }]}
              tooltip="RAGFlow 中的数据集标识符"
            >
              <Select loading={datasetsLoading} placeholder="选择授权给我的数据集"
                notFoundContent="暂无可用数据集，请联系超级管理员授权"
                options={[...(editingKb ? [editingKb.dataset_id] : []), ...datasets].map(id => ({ label: id, value: id }))} />
            </Form.Item>

            <Form.Item
              name="description"
              label="描述"
            >
              <TextArea rows={3} placeholder="知识库的内容描述（可选，帮助判断何时使用该知识库）" />
            </Form.Item>

            <Form.Item
              name="is_active"
              label="启用"
              valuePropName="checked"
            >
              <Switch />
            </Form.Item>

            <ResourceScope editing={!!editingKb} tenantOwned={editingKb?.tenant_owned} />
          </Form>
        </Modal>

        {/* Retrieval Test Modal */}
        <Modal
          title={
            <div className="flex items-center gap-2">
              <SearchOutlined />
              <span>检索测试 - {retrievalKb?.name}</span>
            </div>
          }
          open={retrievalModalOpen}
          onCancel={() => setRetrievalModalOpen(false)}
          footer={null}
          width={800}
          destroyOnHidden
        >
          <Form
            form={retrievalForm}
            layout="vertical"
            initialValues={{ top_k: 5, score_threshold: 0.0 }}
            className="mt-4"
          >
            <Form.Item
              name="query"
              label="查询语句"
              rules={[{ required: true, message: '请输入查询内容' }]}
            >
              <Input.Search
                placeholder="输入要检索的内容..."
                enterButton="检索"
                loading={retrievalLoading}
                onSearch={handleRetrieval}
              />
            </Form.Item>

            <div className="grid grid-cols-2 gap-4 mb-4">
              <Form.Item name="top_k" label="返回条数 (Top K)">
                <InputNumber min={1} max={20} className="w-full" />
              </Form.Item>

              <Form.Item name="score_threshold" label="最低相似度">
                <Slider min={0} max={1} step={0.05} marks={{ 0: '0', 0.5: '0.5', 1: '1.0' }} />
              </Form.Item>
            </div>
          </Form>

          <Divider className="my-2" />

          {/* Results */}
          <div className="mt-4">
            {retrievalError && (
              <Alert
                message={retrievalError}
                type="warning"
                showIcon
                className="mb-4"
              />
            )}

            {retrievalRecords.length > 0 && (
              <>
                <div className="flex items-center justify-between mb-3">
                  <Text strong>
                    找到 {retrievalRecords.length} 条结果
                  </Text>
                  {retrievalTimeMs > 0 && (
                    <Text type="secondary" className="text-xs">
                      耗时 {retrievalTimeMs.toFixed(0)} ms
                    </Text>
                  )}
                </div>
                <div className="space-y-3 max-h-96 overflow-y-auto">
                  {retrievalRecords.map((record, idx) => (
                    <Card
                      key={idx}
                      size="small"
                      className={cn(
                        'border-l-4',
                        record.score >= 0.8 ? 'border-l-green-500' :
                        record.score >= 0.5 ? 'border-l-yellow-500' :
                        'border-l-red-500'
                      )}
                    >
                      <div className="flex items-start justify-between mb-2">
                        <div className="flex items-center gap-2">
                          <Tag color={
                            record.score >= 0.8 ? 'success' :
                            record.score >= 0.5 ? 'warning' :
                            'error'
                          }>
                            {(record.score * 100).toFixed(1)}%
                          </Tag>
                          {record.title && (
                            <Text strong className="text-sm">{record.title}</Text>
                          )}
                        </div>
                      </div>
                      <Text className="text-sm whitespace-pre-wrap leading-relaxed">
                        {record.content}
                      </Text>
                    </Card>
                  ))}
                </div>
              </>
            )}

            {!retrievalLoading && !retrievalError && retrievalRecords.length === 0 && (
              <Empty
                description="输入查询内容并点击检索按钮"
                image={Empty.PRESENTED_IMAGE_SIMPLE}
              />
            )}

            {retrievalLoading && (
              <div className="flex items-center justify-center py-8">
                <Spin indicator={<LoadingOutlined style={{ fontSize: 24 }} spin />} />
                <Text className="ml-3">正在检索...</Text>
              </div>
            )}
          </div>
        </Modal>
      </div>
    </div>
  );
}
