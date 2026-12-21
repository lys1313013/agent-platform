import { ResourceScope } from '@/components/ResourceScope';
import { resourceScope } from '@/lib/resourceScope';
import { getUserId } from '@/lib/auth';
import { errorMessage, isFormValidationError } from '@/lib/errors';
import { useState, useEffect, useCallback, useRef } from 'react';
import {
  ApiOutlined,
  PlusOutlined,
  EditOutlined,
  DeleteOutlined,
  PlayCircleOutlined,
  PoweroffOutlined,
  TeamOutlined,
  CopyOutlined,
  LinkOutlined,
} from '@ant-design/icons';
import {
  Form,
  Segmented,
  Input,
  Select,
  Button,
  Card,
  Typography,
  Spin,
  App,
  Modal,
  Tag,
  Popconfirm,
  Space,
  Empty,
  Tooltip,
  Radio,
  Alert,
  Switch,
  Table,
} from 'antd';
import { channelBindingsApi, agentsApi, channelsApi, toolsApi } from '@/lib/api';
import type { Agent, Channel, ChannelOption, ChannelBinding, ChannelMode, ChannelType, ToolInfo } from '@/lib/types';
import { useAuthStore } from '@/stores/authStore';
import { Navigate, useSearchParams } from 'react-router-dom';
import { cn } from '@/lib/utils';

const { Text, Paragraph } = Typography;
const { Option } = Select;

const STATUS_META: Record<string, { label: string; color: string }> = {
  enabled: { label: '已启用', color: 'green' },
  disabled: { label: '已停用', color: 'default' },
  error: { label: '异常', color: 'red' },
};

const MODE_META: Record<string, { label: string; color: string }> = {
  websocket: { label: 'WebSocket', color: 'blue' },
  webhook: { label: 'Webhook', color: 'purple' },
};

const CHANNEL_TYPE_LABEL: Record<ChannelType, string> = {
  feishu: '飞书',
  wecom: '企微',
  wecom_bot: '企微机器人',
  dingtalk: '钉钉',
};

type SecretField = 'app_secret' | 'encrypt_key' | 'verification_token';

const SECRET_INPUT_PROPS = {
  autoComplete: 'new-password',
  'data-1p-ignore': 'true',
  'data-lpignore': 'true',
} as const;

export default function ChannelsPage() {
  const canUse = useAuthStore((s) => s.permissions.includes('resources.own'));
  return canUse ? <ChannelsPageContent /> : <Navigate to="/" replace />;
}

function ChannelsPageContent() {
  const { message } = App.useApp();
  const [params] = useSearchParams();
  const [view, setView] = useState('mine');
  const [available, setAvailable] = useState<ChannelOption[]>([]);
  const [mine, setMine] = useState<ChannelBinding[]>([]);
  const [directoryLoading, setDirectoryLoading] = useState(true);
  const [unbinding, setUnbinding] = useState<string | null>(null);
  const admin = useAuthStore(s => s.permissions.includes('resources.manage'));

  const [channels, setChannels] = useState<Channel[]>([]);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [agentsLoading, setAgentsLoading] = useState(true);
  const [agentsError, setAgentsError] = useState('');
  const [tools, setTools] = useState<ToolInfo[]>([]);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState('');
  const [directoryError, setDirectoryError] = useState('');
  const [actingChannelId, setActingChannelId] = useState<string | null>(null);
  const [deletingChannelId, setDeletingChannelId] = useState<string | null>(null);

  const [modalOpen, setModalOpen] = useState(false);
  const [editingChannel, setEditingChannel] = useState<Channel | null>(null);
  const [saving, setSaving] = useState(false);
  const [form] = Form.useForm();
  const [mode, setMode] = useState<ChannelMode>('websocket');
  const [channelType, setChannelType] = useState<ChannelType>('feishu');
  const [secretsBeingEdited, setSecretsBeingEdited] = useState<Set<SecretField>>(new Set());

  const [webhookUrl, setWebhookUrl] = useState<string | null>(null);
  const [webhookChannelType, setWebhookChannelType] = useState<ChannelType>('feishu');

  const [bindingsChannel, setBindingsChannel] = useState<Pick<Channel, 'name' | 'id' | 'status'> | null>(null);
  const [bindings, setBindings] = useState<ChannelBinding[]>([]);
  const [bindingsLoading, setBindingsLoading] = useState(false);
  const [bindingsError, setBindingsError] = useState('');
  const bindingRequest = useRef(0);
  const [bindForm] = Form.useForm();
  const [bindingSaving, setBindingSaving] = useState(false);

  const refreshDirectory = useCallback(async () => {
    setDirectoryLoading(true);
    setDirectoryError('');
    try {
      const [options, ownBindings] = await Promise.all([channelsApi.available(), channelBindingsApi.list()]);
      setAvailable(options);
      setMine(ownBindings);
    } catch (err) {
      setDirectoryError(errorMessage(err, '加载可用渠道失败'));
    } finally { setDirectoryLoading(false); }
  }, []);

  const fetchData = useCallback(async () => {
    void refreshDirectory();
    setListError('');
    setLoading(true);
    try {
      // 主列表数据先行加载，渠道列表不依赖下拉选项数据
      const channelList = await channelsApi.list();
      setChannels(channelList);
    } catch (err) {
      setListError(errorMessage(err, '请稍后重试'));
    } finally {
      setLoading(false);
    }

  }, [refreshDirectory]);

  const loadAgents = useCallback(async () => {
    setAgentsLoading(true);
    setAgentsError('');
    try {
      setAgents(await agentsApi.list());
    } catch (err) {
      setAgents([]);
      setAgentsError(errorMessage(err, '智能体加载失败'));
    } finally {
      setAgentsLoading(false);
    }
  }, []);

  useEffect(() => {
    void fetchData();
    void loadAgents();
    toolsApi.list().then(setTools).catch(() => setTools([]));
  }, [fetchData, loadAgents]);

  const requestedId = params.get('agent');
  const requestedAgent = agents.find(a => a.id === requestedId && a.can_edit && a.is_active);
  useEffect(() => {
    // The user may open the form before the agent list arrives.
    if (modalOpen && !editingChannel && requestedAgent && !form.getFieldValue('agent_id')) {
      form.setFieldValue('agent_id', requestedAgent.id);
    }
  }, [modalOpen, editingChannel, requestedAgent, form]);

  const bindingCounts = new Map<string, number>();
  for (const binding of mine) {
    if (!binding.channel_id) continue;
    bindingCounts.set(binding.channel_id, (bindingCounts.get(binding.channel_id) ?? 0) + 1);
  }
  const displayChannels = channels.filter(channel => view === 'public' ? channel.tenant_owned : !channel.tenant_owned);
  const directory = view === 'shared' ? available.filter(item => !item.is_mine) : available.filter(item => mine.some(b => b.channel_id === item.id));
  const directoryView = view === 'shared' || view === 'bindings';
  const loadError = directoryView ? directoryError : listError;
  const agentName = (id: string) => agents.find((a) => a.id === id)?.name ?? id;

  const openModal = (channel?: Channel) => {
    setSecretsBeingEdited(new Set());
    if (channel) {
      setEditingChannel(channel);
      setChannelType(channel.channel_type);
      form.setFieldsValue({
        name: channel.name,
        visibility: channel.visibility === 'legacy' ? 'legacy' : channel.tenant_owned ? 'public' : channel.visibility,
        channel_type: channel.channel_type,
        agent_id: channel.agent_id,
        app_id: channel.app_id,
        app_secret: '',
        encrypt_key: '',
        verification_token: '',
        agentid: (channel.extra_config?.agentid as number) ?? '',
        mode: channel.mode,
        enable_streaming: channel.enable_streaming,
        tool_blacklist: channel.tool_blacklist,
      });
      setMode(channel.mode);
    } else {
      setEditingChannel(null);
      setChannelType('feishu');
      form.resetFields();
      form.setFieldsValue({
        channel_type: 'feishu',
        visibility: view === 'public' ? 'public' : 'private',
        agent_id: requestedAgent?.id,
        mode: 'websocket',
        enable_streaming: true,
        tool_blacklist: [],
      });
      setMode('websocket');
    }
    setModalOpen(true);
  };

  const startEditingSecret = (field: SecretField) => {
    // The input is deliberately not mounted before this explicit action. This
    // prevents password managers from silently replacing a channel credential.
    form.setFieldValue(field, '');
    setSecretsBeingEdited((current) => new Set(current).add(field));
  };

  const handleSave = async () => {
    if (saving) return;
    setSaving(true);
    try {
      const values = await form.validateFields();

      if (editingChannel) {
        const payload: Record<string, unknown> = {
          name: values.name,
          ...(values.visibility !== 'legacy' && resourceScope(values.visibility, true)),
          ...(values.agent_id !== editingChannel.agent_id && { agent_id: values.agent_id }),
          app_id: values.app_id,
          mode: isWecomBot ? 'websocket' : isWecom ? 'webhook' : values.mode,
          enable_streaming: values.enable_streaming,
          tool_blacklist: values.tool_blacklist ?? [],
        };
        if (isWecom && values.agentid) {
          // 合并而非整体覆盖，避免丢弃 extra_config 中 agentid 之外的键；编辑态
          // 未填 AgentID（如 API 直建、无 agentid 的旧渠道改名）时不提交，保留原值。
          payload.extra_config = {
            ...(editingChannel.extra_config ?? {}),
            agentid: Number(values.agentid),
          };
        }
        if (secretsBeingEdited.has('app_secret') && values.app_secret) {
          payload.app_secret = values.app_secret;
        }
        if (secretsBeingEdited.has('encrypt_key') && values.encrypt_key) {
          payload.encrypt_key = values.encrypt_key;
        }
        if (secretsBeingEdited.has('verification_token') && values.verification_token) {
          payload.verification_token = values.verification_token;
        }
        await channelsApi.update(editingChannel.id, payload);
        message.success('渠道已更新。如修改了凭证或连接模式，请重新启用');
      } else {
        const channel = await channelsApi.create({
          ...resourceScope(values.visibility, false),
          name: values.name,
          channel_type: values.channel_type,
          agent_id: values.agent_id,
          app_id: values.app_id,
          app_secret: values.app_secret,
          encrypt_key: values.encrypt_key || null,
          verification_token: values.verification_token || null,
          mode: isWecomBot ? 'websocket' : isWecom ? 'webhook' : values.mode,
          enable_streaming: values.enable_streaming,
          tool_blacklist: values.tool_blacklist ?? [],
          extra_config: isWecom ? { agentid: Number(values.agentid) } : undefined,
        });
        setView(channel.tenant_owned ? 'public' : 'mine');
        if (channel.status === 'enabled') {
          message.success('渠道已创建并启用');
          if (channel.webhook_url) {
            setWebhookUrl(channel.webhook_url);
            setWebhookChannelType(channel.channel_type);
          }
        } else {
          message.warning(`渠道已创建，但自动启用失败：${channel.last_error || '请稍后重试启用'}`);
        }
      }
      setModalOpen(false);
      fetchData();
    } catch (err) {
      if (isFormValidationError(err)) return;
      message.error(errorMessage(err, '操作失败'));
    } finally {
      setSaving(false);
    }
  };

  const handleEnable = async (channel: Channel) => {
    setActingChannelId(channel.id);
    try {
      const result = await channelsApi.enable(channel.id);
      message.success(`渠道「${channel.name}」已启用`);
      if (result.webhook_url) {
        setWebhookUrl(result.webhook_url);
        setWebhookChannelType(channel.channel_type);
      }
      fetchData();
    } catch (err) {
      message.error(errorMessage(err, '启用失败'));
      fetchData();
    } finally {
      setActingChannelId(null);
    }
  };

  const handleDisable = async (channel: Channel) => {
    setActingChannelId(channel.id);
    try {
      await channelsApi.disable(channel.id);
      message.success(`渠道「${channel.name}」已停用`);
      fetchData();
    } catch (err) {
      message.error(errorMessage(err, '停用失败'));
    } finally {
      setActingChannelId(null);
    }
  };

  const handleDelete = async (channel: Channel) => {
    setDeletingChannelId(channel.id);
    try {
      await channelsApi.delete(channel.id);
      message.success('渠道已删除');
      fetchData();
    } catch (err) {
      message.error(`删除失败：${errorMessage(err)}`);
    } finally {
      setDeletingChannelId(null);
    }
  };

  const openBindings = async (channel: Pick<Channel, 'id' | 'name' | 'status'>) => {
    const request = ++bindingRequest.current;
    setBindingsError('');
    setBindingsChannel(channel);
    setBindings([]);
    bindForm.resetFields();
    setBindingsLoading(true);
    try {
      const result = await channelsApi.bindings(channel.id);
      if (request === bindingRequest.current) setBindings(result);
    } catch (err) {
      if (request === bindingRequest.current) setBindingsError(errorMessage(err, '加载绑定列表失败'));
    } finally {
      if (request === bindingRequest.current) setBindingsLoading(false);
    }
  };

  const handleBind = async ({ code }: { code: string }) => {
    if (!bindingsChannel || bindingSaving) return;
    const request = bindingRequest.current;
    setBindingSaving(true);
    try {
      const result = await channelBindingsApi.bind(bindingsChannel.id, code.trim());
      message.success(result.message);
      if (request === bindingRequest.current) await openBindings(bindingsChannel);
      void fetchData();
    } catch (err) {
      message.error(errorMessage(err, '绑定失败'));
    } finally {
      setBindingSaving(false);
    }
  };

  const handleUnbind = async (binding: ChannelBinding) => {
    if (unbinding) return;
    const request = bindingRequest.current;
    setUnbinding(binding.id);
    try {
      await channelBindingsApi.unbind(binding.id);
      message.success('已解绑');
      void fetchData();
      if (bindingsChannel && request === bindingRequest.current) await openBindings(bindingsChannel);
    } catch (err) {
      message.error(errorMessage(err, '解绑失败'));
    } finally { setUnbinding(null); }
  };

  const copyWebhookUrl = () => {
    if (!webhookUrl) return;
    navigator.clipboard.writeText(webhookUrl).then(
      () => message.success('回调地址已复制'),
      () => message.error('复制失败，请手动复制'),
    );
  };

  const isWecom = channelType === 'wecom';
  const isWecomBot = channelType === 'wecom_bot';
  const fields = isWecomBot
    ? {
        appId: { label: 'Bot ID', placeholder: '智能机器人 Bot ID（aib 开头）' },
        appSecret: { label: 'Secret', placeholder: '智能机器人 Secret' },
        encryptKey: { label: 'Encrypt Key', placeholder: '不适用' },
        verificationToken: { label: 'Verification Token', placeholder: '不适用' },
      }
    : isWecom
    ? {
        appId: { label: '企业ID', placeholder: 'ww 开头的企业 ID' },
        appSecret: { label: '应用Secret', placeholder: '应用 Secret（corpsecret）' },
        encryptKey: { label: '回调 EncodingAESKey', placeholder: '43 位 EncodingAESKey' },
        verificationToken: { label: '回调 Token', placeholder: '接收消息的回调 Token' },
      }
    : {
        appId: { label: 'App ID', placeholder: 'cli_xxxxxxxx' },
        appSecret: { label: 'App Secret', placeholder: '输入 App Secret' },
        encryptKey: { label: 'Encrypt Key', placeholder: '事件订阅 Encrypt Key' },
        verificationToken: { label: 'Verification Token', placeholder: '事件订阅 Verification Token' },
      };

  return (
    <div className="flex-1 overflow-y-auto">
      <div className="page-content">
        {/* Header */}
        <div className="mb-6 flex flex-wrap items-start justify-between gap-4">
          <div>
            <h1 className="text-2xl font-bold flex items-center gap-2">
              <ApiOutlined className="text-primary" />
              渠道管理
            </h1>
            <Text type="secondary">
              接入自己的机器人，或绑定共享渠道，在飞书、企微中对话和接收任务通知
            </Text>
          </div>
          <Button type="primary" icon={<PlusOutlined />} onClick={() => openModal()}>
            添加渠道
          </Button>
        </div>

        <div className="mb-5 overflow-x-auto">
          <Segmented value={view} onChange={setView} options={[
            { label: '我的渠道', value: 'mine' },
            { label: '租户共享', value: 'shared' },
            { label: '我的绑定', value: 'bindings' },
            ...(admin ? [{ label: '公共渠道管理', value: 'public' }] : []),
          ]} />
        </div>
        {requestedId && !agentsLoading && !agentsError && (
          <Alert type={requestedAgent ? 'info' : 'warning'} className="mb-4" showIcon
            title={requestedAgent ? `点击“添加渠道”将为「${requestedAgent.name}」接入机器人`
              : '指定智能体不可用，请选择当前租户中有管理权的智能体。'} />
        )}
        {loadError ? (
          <Alert type="error" showIcon title="渠道加载失败" description={loadError}
            action={<Button onClick={() => void (directoryView ? refreshDirectory() : fetchData())}>重新加载</Button>} />
        ) : directoryView ? (
          <Card>
            <Table<ChannelOption> rowKey="id" loading={directoryLoading} dataSource={directory}
              scroll={{ x: 530 }} locale={{ emptyText: view === 'bindings' ? '尚未绑定账号，请在我的渠道或租户共享中绑定。' : '暂无共享渠道' }}
              columns={[
                { title: '渠道', render: (_, c) => <Space>{c.name}<Tag>{CHANNEL_TYPE_LABEL[c.channel_type]}</Tag></Space> },
                { title: '状态', render: (_, c) => STATUS_META[c.status]?.label },
                { title: '我的账号', render: (_, c) => mine.filter(b => b.channel_id === c.id).map(b => b.external_id).join('、') || '未绑定' },
                { title: '操作', render: (_, c) => <Button onClick={() => void openBindings(c)}>管理绑定</Button> },
              ]} />
          </Card>
        ) : loading ? (
          <div className="flex items-center justify-center py-24">
            <Spin size="large" />
          </div>
        ) : displayChannels.length === 0 ? (
          <Card>
            <Empty
              description="添加机器人并绑定本人账号，即可在飞书或企微中对话和接收通知。"
              image={Empty.PRESENTED_IMAGE_SIMPLE}
            >
              <Button type="primary" icon={<PlusOutlined />} onClick={() => openModal()}>
                添加渠道
              </Button>
            </Empty>
          </Card>
        ) : (
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            {displayChannels.map((channel) => {
              const statusInfo = STATUS_META[channel.status] ?? STATUS_META.disabled;
              const modeInfo = MODE_META[channel.mode] ?? MODE_META.websocket;
              const myAccounts = bindingCounts.get(channel.id) ?? 0;
              return (
                <Card
                  key={channel.id}
                  className={cn('transition-all', channel.status === 'disabled' && 'opacity-70')}
                  title={
                    <div className="flex items-center gap-2">
                      <ApiOutlined />
                      <span className="min-w-0 truncate font-semibold" title={channel.name}>{channel.name}</span>
                      <Tag>{channel.visibility === 'legacy' ? '原有绑定' : channel.tenant_owned ? '租户公共' : channel.visibility === 'tenant' ? '已共享' : '私有'}</Tag>
                      <Tag color={statusInfo.color}>{statusInfo.label}</Tag>
                    </div>
                  }
                  extra={
                    <Space size={4}>
                      {channel.status === 'enabled' ? (
                        <Tooltip title="停用">
                          <Button
                            type="text"
                            size="small"
                            icon={<PoweroffOutlined className="text-green-500" />}
                            onClick={() => handleDisable(channel)}
                            loading={actingChannelId === channel.id}
                          />
                        </Tooltip>
                      ) : (
                        <Tooltip title="启用">
                          <Button
                            type="text"
                            size="small"
                            icon={<PlayCircleOutlined />}
                            onClick={() => handleEnable(channel)}
                            loading={actingChannelId === channel.id}
                          />
                        </Tooltip>
                      )}
                      <Tooltip title="编辑">
                        <Button
                          type="text"
                          size="small"
                          icon={<EditOutlined />}
                          onClick={() => openModal(channel)}
                        />
                      </Tooltip>
                      <Popconfirm
                        title="删除渠道？"
                        description={`关联 ${channel.jobs_count} 个任务、${channel.bindings_count} 个账号。请先解除关联，删除后不可恢复。`}
                        onConfirm={() => handleDelete(channel)}
                        okText="删除"
                        okType="danger"
                        cancelText="取消"
                        okButtonProps={{ loading: deletingChannelId === channel.id }}
                      >
                        <Tooltip title="删除">
                          <Button type="text" size="small" danger icon={<DeleteOutlined />} />
                        </Tooltip>
                      </Popconfirm>
                    </Space>
                  }
                >
                  <div className="space-y-2 text-sm">
                    <div className="flex items-center gap-2">
                      <Text type="secondary" className="w-20 shrink-0">接入方式</Text>
                      <Tag color="cyan">{CHANNEL_TYPE_LABEL[channel.channel_type] ?? channel.channel_type}</Tag>
                      <Tag color={modeInfo.color}>{modeInfo.label}</Tag>
                    </div>
                    <div className="flex items-center gap-2">
                      <Text type="secondary" className="w-20 shrink-0">关联智能体</Text>
                      <Text>{agentName(channel.agent_id)}</Text>
                    </div>
                    <div className="flex items-center gap-2">
                      <Text type="secondary" className="w-20 shrink-0">App ID</Text>
                      <Text className="font-mono text-xs" code>{channel.app_id}</Text>
                    </div>
                    <div className="flex items-center gap-2">
                      <Text type="secondary" className="w-20 shrink-0">回复方式</Text>
                      <Tag color={channel.enable_streaming ? 'cyan' : 'default'}>
                        {channel.enable_streaming ? '流式' : '一次性'}
                      </Tag>
                    </div>
                    {channel.tool_blacklist.length > 0 && (
                      <div className="flex items-start gap-2">
                        <Text type="secondary" className="w-20 shrink-0">工具黑名单</Text>
                        <div className="flex flex-wrap gap-1">
                          {channel.tool_blacklist.map((t) => (
                            <Tag key={t} color="orange">{t}</Tag>
                          ))}
                        </div>
                      </div>
                    )}
                    {channel.last_error && (
                      <Alert
                        type="error"
                        showIcon
                        title={<span className="text-xs">{channel.last_error}</span>}
                        className="mt-2"
                      />
                    )}
                    <div className="mt-4 flex flex-wrap items-center justify-between gap-2 border-t border-border pt-3">
                      <Text type="secondary">
                        {directoryLoading ? '正在核对绑定…' : directoryError ? '绑定状态加载失败'
                          : myAccounts ? `已绑定 ${myAccounts} 个本人账号` : '尚未绑定本人账号'}
                      </Text>
                      <Button type="link" icon={<TeamOutlined />} onClick={() => void openBindings(channel)}>
                        {myAccounts || channel.tenant_owned || channel.status !== 'enabled' ? '管理绑定' : '绑定我的账号'}
                      </Button>
                    </div>
                  </div>
                </Card>
              );
            })}
          </div>
        )}

        {/* ---- Create/Edit Modal ---- */}
        <Modal
          title={editingChannel ? '编辑渠道' : '添加渠道'}
          open={modalOpen}
          onOk={handleSave}
          onCancel={() => setModalOpen(false)}
          afterClose={() => form.resetFields()}
          confirmLoading={saving}
          forceRender
          width={640}
          okText="保存"
          cancelText="取消"
        >
          <Form form={form} layout="vertical" className="mt-4" autoComplete="off">
            <Form.Item
              name="name"
              label="渠道名称"
              rules={[{ required: true, message: '请输入渠道名称' }]}
            >
              <Input placeholder="例如：飞书客服机器人" />
            </Form.Item>

            {agentsError && <Alert className="mb-4" type="error" showIcon title="智能体加载失败"
              description={agentsError} action={<Button onClick={() => void loadAgents()}>重新加载</Button>} />}
            <ResourceScope editing={!!editingChannel} tenantOwned={editingChannel?.tenant_owned} legacy={editingChannel?.visibility === 'legacy'} />
            <div className="flex flex-col sm:flex-row sm:gap-4">
              <Form.Item name="channel_type" label="渠道类型" className="sm:w-40">
                <Select
                  disabled={!!editingChannel}
                  onChange={(v) => {
                    setChannelType(v as ChannelType);
                    if (v === 'wecom') {
                      form.setFieldValue('mode', 'webhook');
                      setMode('webhook');
                    } else {
                      // 切回 feishu 等其它类型时重置为默认 websocket，避免上次选择
                      // wecom 强置的 webhook 残留，导致飞书静默以回调模式创建。
                      form.setFieldValue('mode', 'websocket');
                      setMode('websocket');
                    }
                  }}
                >
                  <Option value="feishu">飞书</Option>
                  <Option value="wecom">企微（企业内部应用）</Option>
                  <Option value="wecom_bot">企微机器人（长连接）</Option>
                  <Option value="dingtalk" disabled>钉钉（待支持）</Option>
                </Select>
              </Form.Item>

              <Form.Item
                name="agent_id"
                label="关联智能体"
                rules={[{ required: true, message: '请选择智能体' }]}
                className="flex-1"
                tooltip="渠道消息将由该智能体处理。共享渠道不会改变智能体的使用权限。"
              >
                <Select
                  showSearch
                  optionFilterProp="label"
                  loading={agentsLoading}
                  placeholder={agentsLoading ? '正在加载智能体…' : '选择有管理权的智能体'}
                  options={agents.filter(a => a.can_edit).map((a) => ({ value: a.id, label: a.name, disabled: !a.is_active }))}
                />
              </Form.Item>
            </div>

            {channelType === 'feishu' && (
              <Paragraph type="secondary">
                还没有飞书智能体？{' '}
                <Typography.Link
                  href="https://open.feishu.cn/page/openclaw?form=multiAgent"
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  <LinkOutlined /> 快速创建智能体
                </Typography.Link>
              </Paragraph>
            )}

            <Form.Item
              name="enable_streaming"
              label="流式回复"
              valuePropName="checked"
              tooltip="关闭后等待 Agent 完整生成，再一次性发送最终回复"
            >
              <Switch checkedChildren="开启" unCheckedChildren="关闭" />
            </Form.Item>

            <Form.Item noStyle shouldUpdate={(prev, next) => prev.enable_streaming !== next.enable_streaming}>
              {({ getFieldValue }) => getFieldValue('enable_streaming') && !isWecom && !isWecomBot ? (
                <Alert
                  type="info"
                  showIcon
                  className="mb-4"
                  title="飞书原生流式回复需要额外权限"
                  description={
                    <span>
                      请在飞书开放平台开通并发布 <Text code>cardkit:card:write</Text>
                      （创建与更新卡片）权限；未开通时将自动降级为一次性回复。
                    </span>
                  }
                />
              ) : null}
            </Form.Item>

            <div className="flex gap-4">
              <Form.Item
                name="app_id"
                label={fields.appId.label}
                rules={[{ required: true, message: `请输入${fields.appId.label}` }]}
                className="flex-1"
              >
                <Input placeholder={fields.appId.placeholder} />
              </Form.Item>

              {editingChannel && !secretsBeingEdited.has('app_secret') ? (
                <Form.Item label={fields.appSecret.label} className="flex-1">
                  <Space>
                    <Text type="secondary">已保存，保持原值</Text>
                    <Button type="link" className="px-0" onClick={() => startEditingSecret('app_secret')}>
                      修改
                    </Button>
                  </Space>
                </Form.Item>
              ) : (
                <Form.Item
                  name="app_secret"
                  label={fields.appSecret.label}
                  rules={[{ required: true, message: `请输入${fields.appSecret.label}` }]}
                  className="flex-1"
                >
                  <Input.Password {...SECRET_INPUT_PROPS} placeholder={fields.appSecret.placeholder} />
                </Form.Item>
              )}
            </div>

            {isWecom && (
              <Form.Item
                name="agentid"
                label="应用 AgentID"
                rules={[
                  {
                    // 新建必须填；编辑 API 直建、无 agentid 的渠道时豁免，允许改名/换 Agent。
                    required: !(editingChannel && !editingChannel.extra_config?.agentid),
                    message: '请输入数字应用 AgentID',
                  },
                ]}
                tooltip="企业微信自建应用的 AgentId（数字），见「应用管理 → 应用详情」"
              >
                <Input type="number" placeholder="例如 1000002" />
              </Form.Item>
            )}

            {isWecomBot ? (
              <Alert
                type="info"
                showIcon
                className="mb-4"
                title="企微机器人仅支持 WebSocket 长连接模式"
                description="智能机器人通过 wss://openws.work.weixin.qq.com 长连接收发消息，无需公网回调地址。启用后需在企微后台将 Bot 状态设为「已上线」。"
              />
            ) : isWecom ? (
              <Alert
                type="info"
                showIcon
                className="mb-4"
                title="企微（企业内部应用）仅支持 Webhook 回调连接模式"
                description="请在企微管理后台配置应用回调 URL 并开启接收消息，启用后按下方回调地址配置。"
              />
            ) : (
              <Form.Item
                name="mode"
                label="连接模式"
                rules={[{ required: true }]}
                tooltip="同一渠道同一时刻仅一种模式生效；修改后需重新启用"
              >
                <Radio.Group onChange={(e) => setMode(e.target.value)}>
                  <Radio value="websocket">
                    <div className="inline-block">
                      <span className="font-medium">WebSocket 长连接</span>
                      <Text type="secondary" className="text-xs block">
                        无需公网地址，适合内网/私有化部署
                      </Text>
                    </div>
                  </Radio>
                  <Radio value="webhook">
                    <div className="inline-block">
                      <span className="font-medium">Webhook 回调</span>
                      <Text type="secondary" className="text-xs block">
                        需要公网可访问的回调地址
                      </Text>
                    </div>
                  </Radio>
                </Radio.Group>
              </Form.Item>
            )}

            {(mode === 'webhook' || isWecom) && !isWecomBot && (
              <div className="flex gap-4">
                {editingChannel && !secretsBeingEdited.has('encrypt_key') ? (
                  <Form.Item label={fields.encryptKey.label} className="flex-1">
                    <Space>
                      <Text type="secondary">保持原值</Text>
                      <Button type="link" className="px-0" onClick={() => startEditingSecret('encrypt_key')}>
                        修改
                      </Button>
                    </Space>
                  </Form.Item>
                ) : (
                  <Form.Item
                    name="encrypt_key"
                    label={fields.encryptKey.label}
                    className="flex-1"
                  >
                    <Input.Password {...SECRET_INPUT_PROPS} placeholder={fields.encryptKey.placeholder} />
                  </Form.Item>
                )}
                {editingChannel && !secretsBeingEdited.has('verification_token') ? (
                  <Form.Item label={fields.verificationToken.label} className="flex-1">
                    <Space>
                      <Text type="secondary">保持原值</Text>
                      <Button type="link" className="px-0" onClick={() => startEditingSecret('verification_token')}>
                        修改
                      </Button>
                    </Space>
                  </Form.Item>
                ) : (
                  <Form.Item
                    name="verification_token"
                    label={fields.verificationToken.label}
                    rules={isWecom ? [{ required: true, message: `请输入${fields.verificationToken.label}` }] : undefined}
                    className="flex-1"
                  >
                    <Input.Password {...SECRET_INPUT_PROPS} placeholder={fields.verificationToken.placeholder} />
                  </Form.Item>
                )}
              </div>
            )}

            <Form.Item
              name="tool_blacklist"
              label="工具黑名单"
              tooltip="该渠道会话中禁用的工具（如沙箱命令执行等高危工具）"
            >
              <Select
                mode="multiple"
                placeholder="默认不限制"
                options={tools.map((t) => ({ value: t.name, label: `${t.label} (${t.name})` }))}
                optionFilterProp="label"
              />
            </Form.Item>
          </Form>
        </Modal>

        {/* ---- Webhook URL Modal ---- */}
        <Modal
          title={
            <div className="flex items-center gap-2">
              <LinkOutlined />
              <span>Webhook 回调地址</span>
            </div>
          }
          open={!!webhookUrl}
          onCancel={() => setWebhookUrl(null)}
          footer={null}
          width={560}
        >
          <div className="mt-4 space-y-3">
            <Text type="secondary">
              {webhookChannelType === 'wecom'
                ? '请将以下地址填入企业微信管理后台「应用管理 → 应用 → 接收消息 → 设置API接收」：'
                : '请将以下地址填入飞书开放平台「事件订阅 → 请求地址」中：'}
            </Text>
            <div className="flex items-center gap-2">
              <Paragraph
                copyable={{ text: webhookUrl ?? '', icon: <CopyOutlined /> }}
                className="flex-1 font-mono text-xs bg-muted/50 p-2 rounded mb-0 break-all"
              >
                {webhookUrl}
              </Paragraph>
            </div>
            <Button type="primary" icon={<CopyOutlined />} onClick={copyWebhookUrl} block>
              复制回调地址
            </Button>
          </div>
        </Modal>

        {/* ---- Bindings Modal ---- */}
        <Modal
          title={`用户绑定 — ${bindingsChannel?.name ?? ''}`}
          open={!!bindingsChannel}
          forceRender
          onCancel={() => {
            ++bindingRequest.current;
            bindForm.resetFields();
            setBindingsLoading(false);
            setBindingsChannel(null);
          }}
          footer={null}
          width={720}
        >
          <Alert type="info" showIcon className="mb-4" title="绑定仅对当前渠道生效" description="向该渠道机器人发送 /bind 获取 6 位绑定码，再在下方绑定到当前登录账号。" />
          <Form form={bindForm} layout="inline" onFinish={handleBind} className="mb-4">
            <Form.Item name="code" rules={[{ required: true, message: '请输入绑定码' }, { pattern: /^\d{6}$/, message: '绑定码为 6 位数字' }]}>
              <Input placeholder="6 位绑定码" maxLength={6} />
            </Form.Item>
            <Form.Item>
              <Button type="primary" htmlType="submit" loading={bindingSaving} disabled={bindingsChannel?.status !== 'enabled'}>绑定我的账号</Button>
            </Form.Item>
          </Form>
          {bindingsError ? (
            <Alert type="error" showIcon title={bindingsError}
              action={<Button onClick={() => bindingsChannel && void openBindings(bindingsChannel)}>重新加载</Button>} />
          ) : <Table
            rowKey="id"
            size="small"
            scroll={{ x: 580 }}
            loading={bindingsLoading}
            dataSource={bindings}
            pagination={false}
            locale={{ emptyText: '暂无绑定用户' }}
            columns={[
              {
                title: '外部用户 ID',
                dataIndex: 'external_id',
                render: (v: string) => <Text className="font-mono text-xs">{v}</Text>,
              },
              {
                title: '平台用户',
                dataIndex: 'user_id',
                render: (userId: string) => userId === getUserId() ? '当前账号' : userId,
              },
              {
                title: '绑定时间',
                dataIndex: 'created_at',
                width: 180,
                render: (v: string) => (v ? new Date(v).toLocaleString() : '-'),
              },
              {
                title: '操作',
                render: (_: unknown, binding: ChannelBinding) => (
                  <Popconfirm title="解除该渠道的账号绑定？" description="关联的定时任务将停止向此账号推送。" okButtonProps={{ loading: unbinding === binding.id }} onConfirm={() => handleUnbind(binding)}>
                    <Button type="link" danger>解绑</Button>
                  </Popconfirm>
                ),
              },
            ]}
          />}
        </Modal>
      </div>
    </div>
  );
}
