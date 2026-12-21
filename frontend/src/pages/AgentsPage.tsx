import { ResourceFilter, ResourceScope } from '@/components/ResourceScope';
import { matchesScope, resourceScope } from '@/lib/resourceScope';
import { errorMessage, isFormValidationError } from '@/lib/errors';
import { usePageQuery, queryChoice } from '@/hooks/usePageQuery';
import { useState, useEffect, useCallback } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import {
  RobotOutlined,
  PlusOutlined,
  EditOutlined,
  DeleteOutlined,
  EllipsisOutlined,
  ApiOutlined,
  CommentOutlined,
} from '@ant-design/icons';
import {
  Alert,
  Form,
  Input,
  Select,
  Button,
  Typography,
  Spin,
  App,
  Modal,
  Tag,
  Card,
  Empty,
  Dropdown,
} from 'antd';
import { agentsApi, toolsApi } from '@/lib/api';
import type { Agent, ToolInfo } from '@/lib/types';
import { getAgentIcon, AGENT_ICON_OPTIONS, DEFAULT_ICON } from '@/lib/agent-icons';
import { frontendActionRegistry } from '@/lib/uiActions/registry';
import { dispatchRealClick } from '@/lib/uiActions/snapshot';

const { Text } = Typography;
const { TextArea } = Input;
const { Option } = Select;

export default function AgentsPage() {
  const { message } = App.useApp();
  const navigate = useNavigate();

  const [params, updateQuery] = usePageQuery();
  const search = params.get('q') ?? '';
  const status = queryChoice(params.get('status'), ['all', 'active', 'inactive'], 'all');
  const [loadError, setLoadError] = useState('');
  const [agents, setAgents] = useState<Agent[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [allTools, setAllTools] = useState<ToolInfo[]>([]);

  const fetchData = useCallback(async () => {
    setLoading(true);
    setLoadError('');
    try {
      const [a, t] = await Promise.all([
        agentsApi.adminList(),
        // 工具列表仅用于卡片上的内建工具计数，失败兜底为空数组，不阻塞主列表
        toolsApi.list().catch(() => [] as ToolInfo[]),
      ]);
      setAgents(a);
      setAllTools(t);
    } catch (err: unknown) {
      setLoadError(err instanceof Error ? `加载智能体失败：${errorMessage(err)}` : '加载智能体失败，请重试');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { fetchData(); }, [fetchData]);

  // 页内操作动作注册（docs/22-浏览器页面自动化 M3）：打开新建智能体弹窗
  useEffect(() => {
    return frontendActionRegistry.register({
      name: 'agents.open_create_modal',
      description: '打开新建智能体弹窗',
      risk: 'write',
      anchorSelector: '[data-ui-action="agents.open_create_modal"]',
      handler: async () => {
        const el = document.querySelector('[data-ui-action="agents.open_create_modal"]');
        if (!el) throw new Error('action_not_available');
        const rect = el.getBoundingClientRect();
        dispatchRealClick(el, rect.left + rect.width / 2, rect.top + rect.height / 2);
        return { opened: 'create_agent_modal' };
      },
    });
  }, []);

  // ---- Agent CRUD ----
  const [scope, setScope] = useState('all');
  const [modalOpen, setModalOpen] = useState(false);
  const [editingAgent, setEditingAgent] = useState<Agent | null>(null);
  const [form] = Form.useForm();

  const openModal = (agent?: Agent) => {
    if (agent) {
      setEditingAgent(agent);
      form.setFieldsValue({
        name: agent.name,
        description: agent.description || '',
        icon: agent.icon,
        visibility: agent.tenant_owned ? 'public' : agent.visibility,
      });
    } else {
      setEditingAgent(null);
      form.resetFields();
      form.setFieldsValue({ icon: 'robot', visibility: 'private' });
    }
    setModalOpen(true);
  };

  const handleSave = async () => {
    if (saving) return;
    try {
      const values = await form.validateFields();
      setSaving(true);
      const payload = {
        name: values.name,
        description: values.description || undefined,
        icon: values.icon,
        ...resourceScope(values.visibility, !!editingAgent),
      };
      if (editingAgent) {
        await agentsApi.adminUpdate(editingAgent.id, payload);
        message.success('智能体已更新');
        setModalOpen(false);
        fetchData();
      } else {
        const created = await agentsApi.adminCreate(payload);
        message.success('智能体已创建，正在跳转到配置页面...');
        setModalOpen(false);
        fetchData();
        navigate(`/agents/${created.id}/chat`);
      }
    } catch (err) {
      if (isFormValidationError(err)) return;
      message.error(errorMessage(err, '操作失败'));
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (id: string) => {
    try {
      await agentsApi.adminDelete(id);
      message.success('智能体已删除');
      fetchData();
    } catch (err) {
      message.error(errorMessage(err, '删除失败'));
    }
  };

  const displayAgents = agents.filter(agent =>
    matchesScope(agent, scope) &&
    (!search.trim() || `${agent.name} ${agent.description ?? ''}`.toLowerCase().includes(search.trim().toLowerCase()))
    && (status === 'all' || agent.is_active === (status === 'active')),
  );

  // Build set of built-in tool names to exclude MCP tools from count
  const builtinToolNames = new Set(
    allTools.filter((t) => t.category !== 'mcp').map((t) => t.name),
  );
  const getBuiltinToolCount = (agent: Agent) =>
    (agent.enabled_tools || []).filter((t) => builtinToolNames.has(t)).length;

  return (
    <div className="flex-1 overflow-y-auto">
      <div className="page-content">
        <div className="mb-6 flex flex-wrap items-start justify-between gap-4">
          <div><h1 className="text-2xl font-bold flex items-center gap-2">
            <RobotOutlined className="text-primary" />
            智能体
          </h1>
          <Text type="secondary">
            选择一个智能体开始对话，或创建新的智能体
          </Text></div>
          <Button type="primary" icon={<PlusOutlined />} onClick={() => openModal()} data-ui-action="agents.open_create_modal">添加智能体</Button>
        </div>
        <div className="mb-5 flex flex-wrap items-center gap-3">
          <ResourceFilter value={scope} onChange={setScope} />
          <Input aria-label="搜索智能体" placeholder="搜索名称或描述…" value={search} allowClear onChange={e => updateQuery({ q: e.target.value })} className="w-full sm:max-w-sm" />
          <Select aria-label="智能体状态" value={status} onChange={value => updateQuery({ status: value === 'all' ? null : value })} className="w-32" options={[{ value: 'all', label: '全部状态' }, { value: 'active', label: '启用' }, { value: 'inactive', label: '禁用' }]} />
          <Text type="secondary">{displayAgents.length} / {agents.length} 个智能体</Text>
        </div>
        {loadError && <Alert className="mb-4" type="error" showIcon title={loadError} action={<Button onClick={fetchData}>重试</Button>} />}

        {loading ? (
          <div className="flex items-center justify-center py-24">
            <Spin size="large" />
          </div>
        ) : loadError ? null : displayAgents.length === 0 ? (
          <div className="flex flex-col items-center gap-4">
            <Empty description={agents.length ? "没有匹配的智能体" : "还没有智能体"} />
            {agents.length > 0 && <Button onClick={() => { setScope('all'); updateQuery({ q: null, status: null }); }}>清除筛选</Button>}
            <Button type="primary" icon={<PlusOutlined />} onClick={() => openModal()}>
              添加智能体
            </Button>
          </div>
        ) : (
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
            {displayAgents.map((agent) => (
              <Card
                key={agent.id}
                className={`transition-all hover:shadow-lg relative ${
                  !agent.is_active ? 'opacity-60' : ''
                }`}
              >
                {/* Status badge */}
                <div className="absolute top-3 right-3">
                  {agent.is_active ? (
                    <Tag color="green" className="text-xs">启用</Tag>
                  ) : (
                    <Tag color="red" className="text-xs">禁用</Tag>
                  )}
                </div>

                {/* Card content — clickable area */}
                <Link
                  className="flex flex-col items-center text-center gap-3 py-2 text-foreground rounded-lg"
                  to={`/agents/${agent.id}/chat`}
                >
                  <div className="text-4xl">
                    {getAgentIcon(agent.icon || DEFAULT_ICON)}
                  </div>
                  <div>
                    <div className="font-semibold text-base break-words">{agent.name}</div>
                    {agent.description && (
                      <Text type="secondary" className="text-sm line-clamp-2">
                        {agent.description}
                      </Text>
                    )}
                  </div>
                  <div className="flex flex-wrap justify-center gap-1">
                    {agent.model_name && (
                      <Tag className="text-xs">{agent.model_name}</Tag>
                    )}
                    <Tag color={agent.visibility === 'private' ? 'gold' : 'cyan'} className="text-xs">
                      {agent.tenant_owned ? '租户公共' : agent.visibility === 'private' ? '只有我可见' : '租户内可见'}
                    </Tag>
                    {(() => {
                      const builtinCount = getBuiltinToolCount(agent);
                      return builtinCount > 0 && (
                        <Tag color="blue" className="text-xs">
                          {builtinCount} 个工具
                        </Tag>
                      );
                    })()}
                    {agent.mcp_server_ids?.length > 0 && (
                      <Tag color="geekblue" className="text-xs">
                        {agent.mcp_server_ids.length} 个 MCP
                      </Tag>
                    )}
                    {agent.children_count > 0 && (
                      <Tag color="cyan" className="text-xs">
                        {agent.children_count} 个子智能体
                      </Tag>
                    )}
                  </div>
                </Link>

                {/* Action menu (3-dot dropdown) */}
                <div className="absolute bottom-2 right-2">
                    <Dropdown
                      menu={{
                        items: [
                          {
                            key: 'edit',
                            label: '编辑',
                            icon: <EditOutlined />,
                            disabled: !agent.can_edit,
                            onClick: () => openModal(agent),
                          },
                          {
                            key: 'channel',
                            label: '接入通知渠道',
                            icon: <CommentOutlined />,
                            disabled: !agent.can_edit || !agent.is_active,
                            onClick: () => navigate(`/channels?agent=${agent.id}`),
                          },
                          {
                            key: 'api',
                            label: 'API 文档',
                            icon: <ApiOutlined />,
                            onClick: () => navigate(`/agents/${agent.id}/api`),
                          },
                          {
                            key: 'portal',
                            label: '用户端打开',
                            icon: <CommentOutlined />,
                            onClick: () => navigate(`/portal/agents/${agent.id}/chat`),
                          },
                          { type: 'divider' },
                          {
                            key: 'delete',
                            label: '删除',
                            icon: <DeleteOutlined />,
                            danger: true,
                            disabled: !agent.can_edit,
                            onClick: () => {
                              Modal.confirm({
                                title: '确定删除该智能体？',
                                content: `即将删除智能体「${agent.name}」，此操作不可撤销。`,
                                okText: '删除',
                                okType: 'danger',
                                cancelText: '取消',
                                onOk: () => handleDelete(agent.id),
                              });
                            },
                          },
                        ],
                      }}
                      trigger={['click']}
                      placement="bottomRight"
                    >
                      <Button
                        type="text"
                        size="small"
                        aria-label={`${agent.name} 的操作`}
                        icon={<EllipsisOutlined />}
                        onClick={(e) => e.stopPropagation()}
                        className="opacity-60 hover:opacity-100 transition-opacity"
                      />
                  </Dropdown>
                </div>
              </Card>
            ))}


          </div>
        )}
      </div>

      {/* Agent CRUD Modal */}
      <Modal
          title={editingAgent ? '编辑智能体' : '添加智能体'}
          open={modalOpen}
          onOk={handleSave}
          onCancel={() => setModalOpen(false)}
          confirmLoading={saving}
          width={480}
          destroyOnHidden
          okText={editingAgent ? '保存' : '创建并配置'}
        >
          <Form
            form={form}
            layout="vertical"
            initialValues={{ icon: 'robot', visibility: 'private' }}
          >
            <Form.Item
              name="name"
              label="名称"
              rules={[{ required: true, message: '请输入智能体名称' }]}
            >
              <Input placeholder="如：编程助手、文档专家" />
            </Form.Item>

            <Form.Item name="description" label="描述">
              <TextArea rows={3} placeholder="简短描述智能体的能力" />
            </Form.Item>

            <Form.Item name="icon" label="图标">
              <Select>
                {AGENT_ICON_OPTIONS.map(opt => (
                  <Option key={opt.value} value={opt.value}>
                    <span className="inline-flex items-center gap-2">
                      <opt.icon size={16} />
                      {opt.label}
                    </span>
                  </Option>
                ))}
              </Select>
            </Form.Item>

            <ResourceScope editing={!!editingAgent} tenantOwned={editingAgent?.tenant_owned} />
          </Form>
          <div className="text-xs text-muted-foreground mt-2 -mb-2">
            {editingAgent
              ? '提示词、模型、工具、技能等配置可在智能体详情页面中修改。'
              : '创建后可在智能体页面中配置提示词、模型、工具、技能等详细内容。'}
          </div>
        </Modal>
    </div>
  );
}
