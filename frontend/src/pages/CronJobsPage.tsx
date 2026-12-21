import { errorMessage, isFormValidationError } from '@/lib/errors';
import { useState, useEffect, useCallback, useRef } from 'react';
import {
  ClockCircleOutlined,
  PlusOutlined,
  EditOutlined,
  DeleteOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
  RobotOutlined,
  HistoryOutlined,
  RedoOutlined,
} from '@ant-design/icons';
import {
  Form,
  Input,
  Button,
  Card,
  App,
  Modal,
  Tag,
  Popconfirm,
  Switch,
  Empty,
  Tooltip,
  Typography,
  Select,
  Table,
} from 'antd';
import { cronJobsApi, agentsApi, channelsApi, channelBindingsApi, modelsApi } from '@/lib/api';
import type { CronJob, Agent, ChannelOption, ChannelBinding, CronJobRun, ModelMeta } from '@/lib/types';
import { useAuthStore } from '@/stores/authStore';
import { Navigate } from 'react-router-dom';
import { cn } from '@/lib/utils';
import { cronToLabel, storedCronForEditing } from '@/lib/cron';
import CronDeliveryStatus from '@/components/cron/CronDeliveryStatus';

const { Text } = Typography;
const { TextArea } = Input;

// datetime-local value is a naive string; treat it as Beijing time (UTC+8)
const toBeijingIso = (naive: string): string => {
  const m = naive.match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/);
  if (!m) return new Date(naive).toISOString();
  const [, y, mo, d, h, mi] = m;
  const bj = new Date(
    Date.UTC(Number(y), Number(mo) - 1, Number(d), Number(h) - 8, Number(mi)),
  );
  return bj.toISOString();
};

// aware ISO instant -> "YYYY-MM-DDTHH:mm" wall-clock in Beijing time
const toBeijingLocalInput = (iso: string): string => {
  const bj = new Date(new Date(iso).getTime() + 8 * 3600 * 1000);
  const pad = (n: number) => String(n).padStart(2, '0');
  return (
    `${bj.getUTCFullYear()}-${pad(bj.getUTCMonth() + 1)}-${pad(bj.getUTCDate())}` +
    `T${pad(bj.getUTCHours())}:${pad(bj.getUTCMinutes())}`
  );
};

export default function CronJobsPage() {
  const canUse = useAuthStore((s) => s.permissions.includes('resources.own'));
  return canUse ? <CronJobsPageContent /> : <Navigate to="/" replace />;
}

function CronJobsPageContent() {
  const { message, modal } = App.useApp();
  const creation = useRef<{ payload: string; id: string } | null>(null);
  const saveInFlight = useRef(false);

  const [jobs, setJobs] = useState<CronJob[]>([]);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [models, setModels] = useState<ModelMeta[]>([]);
  const [channels, setChannels] = useState<ChannelOption[]>([]);
  const [bindings, setBindings] = useState<ChannelBinding[]>([]);
  const [recipientsLoading, setRecipientsLoading] = useState(true);
  const [loading, setLoading] = useState(true);

  const [modalOpen, setModalOpen] = useState(false);
  const [editingJob, setEditingJob] = useState<CronJob | null>(null);
  const [saving, setSaving] = useState(false);
  const [togglingId, setTogglingId] = useState<string | null>(null);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [runningId, setRunningId] = useState<string | null>(null);
  const [form] = Form.useForm();
  const selectedAgent = Form.useWatch('agent_id', form);
  const selectedChannel = Form.useWatch('channel_id', form);
  const recipients = bindings.filter(b => b.channel_id === selectedChannel);
  useEffect(() => {
    let current = true;
    setRecipientsLoading(true);
    Promise.all([channelsApi.available(true, selectedAgent), channelBindingsApi.list()])
      .then(([options, mine]) => {
        if (!current) return;
        setChannels(options.sort((a, b) => Number(b.matches_agent) - Number(a.matches_agent)));
        setBindings(mine);
      })
      .catch(() => { if (current) message.error('通知渠道加载失败'); })
      .finally(() => { if (current) setRecipientsLoading(false); });
    return () => { current = false; };
  }, [selectedAgent, message]);

  const [runsOpen, setRunsOpen] = useState(false);
  const [runsJob, setRunsJob] = useState<CronJob | null>(null);
  const [runs, setRuns] = useState<CronJobRun[]>([]);
  const [runsLoading, setRunsLoading] = useState(false);
  const [runsPage, setRunsPage] = useState(1);
  const [runsTotal, setRunsTotal] = useState(0);

  const fetchData = useCallback(async () => {
    setLoading(true);
    try {
      const result = await cronJobsApi.list();
      setJobs(result.items);
    } catch (err) {
      message.error(errorMessage(err, '加载数据失败'));
    } finally {
      setLoading(false);
    }
  }, [message]);

  useEffect(() => {
    agentsApi.list().then(setAgents).catch(() => setAgents([]));
    modelsApi.list().then(setModels).catch(() => setModels([]));
    fetchData();
  }, [fetchData]);

  const openModal = (job?: CronJob) => {
    creation.current = null;
    if (job) {
      setEditingJob(job);
      form.setFieldsValue({
        name: job.name,
        agent_id: job.agent_id || undefined,
        model_id: job.model_id || undefined,
        cron_expr: job.cron_expr ? storedCronForEditing(job.cron_expr) : '',
        run_at: job.run_at ? toBeijingLocalInput(job.run_at) : '',
        message: job.message || '',
        task_config_json: job.task_config && Object.keys(job.task_config).length > 0
          ? JSON.stringify(job.task_config, null, 2)
          : '',
        channel_id: job.channel_id || undefined,
        channel_binding_id: job.channel_binding_id || undefined,
        is_active: job.is_active,
      });
    } else {
      setEditingJob(null);
      form.resetFields();
      form.setFieldsValue({ is_active: true });
    }
    setModalOpen(true);
  };

  const handleSave = async () => {
    if (saveInFlight.current) return;
    saveInFlight.current = true;
    try {
      const values = await form.validateFields();
      let taskConfig: Record<string, unknown> = {};
      if (values.task_config_json) {
        try {
          taskConfig = JSON.parse(values.task_config_json);
        } catch {
          message.error('高级配置 JSON 格式无效');
          return;
        }
      }

      setSaving(true);
      const payload = {
        name: values.name,
        agent_id: values.agent_id || null,
        model_id: values.model_id || null,
        cron_expr: values.cron_expr || null,
        run_at: values.run_at ? toBeijingIso(values.run_at) : null,
        message: values.message || null,
        task_config: taskConfig,
        channel_id: values.channel_id || null,
        channel_binding_id: values.channel_id ? values.channel_binding_id ?? recipients[0]?.id : null,
        is_active: values.is_active,
      };

      if (editingJob) {
        await cronJobsApi.update(editingJob.id, payload);
        message.success('任务已更新');
      } else {
        let allowDuplicate = false;
        if (jobs.some(j => j.name === payload.name && j.is_active === payload.is_active)) {
          allowDuplicate = await new Promise<boolean>(resolve => modal.confirm({
            title: '已存在同名任务',
            content: '配置完全相同的任务会被拒绝重复创建。若配置不同，是否仍需保留两条任务？',
            okText: '保留两条不同配置的任务', cancelText: '返回修改',
            onOk: () => { resolve(true); }, onCancel: () => { resolve(false); },
          }));
          if (!allowDuplicate) return;
        }
        const signature = JSON.stringify(payload);
        if (creation.current?.payload !== signature) {
          creation.current = { payload: signature, id: crypto.randomUUID() };
        }
        await cronJobsApi.create({ ...payload, request_id: creation.current.id, allow_duplicate: allowDuplicate });
        message.success('任务已创建');
      }
      setModalOpen(false);
      fetchData();
    } catch (err) {
      if (isFormValidationError(err)) return;
      message.error(errorMessage(err, '操作失败'));
    } finally {
      saveInFlight.current = false;
      setSaving(false);
    }
  };

  const handleDelete = async (id: string) => {
    setDeletingId(id);
    try {
      await cronJobsApi.delete(id);
      message.success('任务已删除');
      fetchData();
    } catch (err) {
      message.error(errorMessage(err, '删除失败'));
    } finally {
      setDeletingId(null);
    }
  };

  const handleToggle = async (job: CronJob) => {
    setTogglingId(job.id);
    try {
      await cronJobsApi.update(job.id, { is_active: !job.is_active });
      message.success(job.is_active ? '任务已暂停' : '任务已启用');
      fetchData();
    } catch (err) {
      message.error(errorMessage(err, '操作失败'));
    } finally {
      setTogglingId(null);
    }
  };

  const handleRunNow = async (job: CronJob) => {
    if (runningId) return; // 防重复提交
    setRunningId(job.id);
    try {
      await cronJobsApi.runNow(job.id);
      message.success('任务已触发执行');
      fetchData();
    } catch (err) {
      message.error(errorMessage(err, '手动执行失败'));
    } finally {
      setRunningId(null);
    }
  };

  const loadRuns = async (job: CronJob, pageNum: number) => {
    setRunsLoading(true);
    try {
      const result = await cronJobsApi.runs(job.id, {
        limit: 10,
        offset: (pageNum - 1) * 10,
      });
      setRuns(result.items);
      setRunsTotal(result.total);
    } catch (err) {
      message.error(errorMessage(err, '加载运行记录失败'));
    } finally {
      setRunsLoading(false);
    }
  };

  const openRuns = (job: CronJob) => {
    setRunsJob(job);
    setRunsPage(1);
    setRunsOpen(true);
    loadRuns(job, 1);
  };

  const onRunsPageChange = (pageNum: number) => {
    setRunsPage(pageNum);
    if (runsJob) loadRuns(runsJob, pageNum);
  };

  const getAgentName = (agentId: string | null): string => {
    if (!agentId) return '';
    const agent = agents.find((a) => a.id === agentId);
    return agent ? agent.name : agentId.slice(0, 8) + '...';
  };

  const getChannelName = (channelId: string | null): string => {
    if (!channelId) return '';
    const channel = channels.find((c) => c.id === channelId);
    return channel ? channel.name : channelId.slice(0, 8) + '...';
  };

  const formatTime = (t: string | null): string => {
    if (!t) return '从未执行';
    return new Date(t).toLocaleString('zh-CN');
  };

  const formatDuration = (ms: number | null): string => {
    if (ms == null) return '-';
    if (ms < 1000) return `${ms} ms`;
    return `${(ms / 1000).toFixed(1)} s`;
  };

  const runStatusTag = (status: string) => {
    if (status === 'success') return <Tag color="green">成功</Tag>;
    if (status === 'failed') return <Tag color="red">失败</Tag>;
    return <Tag color="processing">运行中</Tag>;
  };

  const runsColumns = [
    {
      title: '开始时间',
      dataIndex: 'started_at',
      key: 'started_at',
      width: 170,
      render: (t: string | null) => (t ? new Date(t).toLocaleString('zh-CN') : '-'),
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 90,
      render: runStatusTag,
    },
    {
      title: '通知',
      dataIndex: 'delivery_status',
      key: 'delivery_status',
      width: 110,
      render: (_: string, record: CronJobRun) => <CronDeliveryStatus run={record} />,
    },
    {
      title: '耗时',
      dataIndex: 'duration_ms',
      key: 'duration_ms',
      width: 90,
      render: formatDuration,
    },
    {
      title: '结果',
      dataIndex: 'output',
      key: 'result',
      render: (_: string, record: CronJobRun) => {
        if (record.status === 'success') {
          return (
            <span className="line-clamp-2 text-xs">{record.output || '(空输出)'}</span>
          );
        }
        if (record.status === 'failed') {
          return <span className="line-clamp-2 text-xs text-red-500">{record.error || '未知错误'}</span>;
        }
        return <span className="text-xs text-muted-foreground">执行中…</span>;
      },
    },
  ];

  return (
    <div className="flex h-full flex-col overflow-hidden">
      {/* Header */}
      <div className="flex items-center justify-between px-6 py-4">
        <div>
          <h2 className="text-lg font-bold text-foreground">定时任务</h2>
          <p className="mt-0.5 text-sm text-muted-foreground">
            管理定时执行的自动化任务
          </p>
        </div>
        <Button type="primary" icon={<PlusOutlined />} disabled={loading} onClick={() => openModal()}>
          新建任务
        </Button>
      </div>

      {/* Content */}
      <div className="flex-1 overflow-y-auto px-6 pb-6">
        {loading ? (
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
            {[0, 1, 2].map((i) => (
              <Card key={i} loading />
            ))}
          </div>
        ) : jobs.length === 0 ? (
          <Card className="flex items-center justify-center py-16">
            <Empty description="暂无定时任务">
              <Button type="primary" icon={<PlusOutlined />} onClick={() => openModal()}>
                新建任务
              </Button>
            </Empty>
          </Card>
        ) : (
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
            {jobs.map((job) => (
              <Card
                key={job.id}
                className={cn(
                  'transition-all hover:shadow-md',
                  !job.is_active && 'opacity-60',
                )}
                title={
                  <div className="flex items-center gap-2">
                    <ClockCircleOutlined
                      className={job.is_active ? 'text-green-500' : 'text-muted-foreground'}
                    />
                    <Text strong className="max-w-[180px] truncate">
                      {job.name}
                    </Text>
                  </div>
                }
                extra={
                  <div className="flex items-center gap-1">
                    <Tooltip title="手动执行一次">
                      <Button
                        size="small"
                        type="text"
                        icon={<RedoOutlined />}
                        loading={runningId === job.id}
                        onClick={() => handleRunNow(job)}
                      />
                    </Tooltip>
                    <Tooltip title="运行记录">
                      <Button
                        size="small"
                        type="text"
                        icon={<HistoryOutlined />}
                        onClick={() => openRuns(job)}
                      />
                    </Tooltip>
                    <Tooltip title={job.is_active ? '暂停' : '启用'}>
                      <Button
                        size="small"
                        type="text"
                        icon={job.is_active ? <PauseCircleOutlined /> : <PlayCircleOutlined />}
                        loading={togglingId === job.id}
                        onClick={() => handleToggle(job)}
                      />
                    </Tooltip>
                    <Button
                      size="small"
                      type="text"
                      icon={<EditOutlined />}
                      onClick={() => openModal(job)}
                    />
                    <Popconfirm
                      title="确定删除此任务？"
                      onConfirm={() => handleDelete(job.id)}
                      okText="删除"
                      cancelText="取消"
                      okButtonProps={{ danger: true }}
                    >
                      <Button size="small" type="text" danger icon={<DeleteOutlined />} loading={deletingId === job.id} />
                    </Popconfirm>
                  </div>
                }
              >
                <div className="space-y-2">
                  {/* Agent */}
                  {job.agent_id && (
                    <div className="flex items-center gap-1.5">
                      <RobotOutlined className="text-xs text-muted-foreground" />
                      <Text className="text-sm">{getAgentName(job.agent_id)}</Text>
                    </div>
                  )}

                  <div>
                    <Text type="secondary" className="text-xs">
                      执行模型: {job.model_id
                        ? models.find(m => m.id === job.model_id)?.name || '指定模型不可用'
                        : '跟随智能体（未配置时使用租户默认模型）'}
                    </Text>
                  </div>

                  {/* Schedule info */}
                  <div>
                    {job.cron_expr ? (
                      <Tag color="blue">{cronToLabel(job.cron_expr)}</Tag>
                    ) : job.run_at ? (
                      <Tag color="orange">单次: {formatTime(job.run_at)}</Tag>
                    ) : (
                      <Tag>无调度</Tag>
                    )}
                    <Tag color={job.is_active ? 'green' : 'default'}>
                      {job.is_active ? '运行中' : '已暂停'}
                    </Tag>
                    {job.channel_id && (
                      <Tag color="purple">推送: {getChannelName(job.channel_id)}</Tag>
                    )}
                  </div>

                  {/* Cron expression raw */}
                  {job.cron_expr && (
                    <div>
                      <Text type="secondary" className="text-xs">{job.cron_expr}</Text>
                    </div>
                  )}

                  {/* Message preview */}
                  {job.message && (
                    <div>
                      <Text type="secondary" className="text-xs line-clamp-2">
                        {job.message}
                      </Text>
                    </div>
                  )}

                  {/* Last run */}
                  <div>
                    <Text type="secondary" className="text-xs">
                      上次执行: {formatTime(job.last_run_at)}
                    </Text>
                  </div>
                </div>
              </Card>
            ))}
          </div>
        )}
      </div>

      {/* Create/Edit Modal */}
      <Modal
        title={editingJob ? '编辑任务' : '新建任务'}
        open={modalOpen}
        onOk={handleSave}
        onCancel={() => setModalOpen(false)}
        okText="保存"
        cancelText="取消"
        confirmLoading={saving}
        destroyOnHidden
        width={600}
      >
        <Form form={form} layout="vertical" initialValues={{ is_active: true }}>
          <Form.Item
            name="name"
            label="任务名称"
            rules={[{ required: true, message: '请输入任务名称' }]}
          >
            <Input placeholder="例如：每日早报推送" maxLength={256} />
          </Form.Item>

          <Form.Item
            name="agent_id"
            label="关联智能体"
            tooltip="选择此任务要触发的智能体"
          >
            <Select
              placeholder="选择智能体（可选）"
              allowClear
              showSearch
              optionFilterProp="label"
              notFoundContent={agents.length === 0 ? '暂无智能体，请先创建智能体' : '无匹配结果'}
              options={agents.map((a) => ({
                value: a.id,
                label: a.name,
              }))}
            />
          </Form.Item>

          <Form.Item
            name="model_id"
            label="执行模型"
            tooltip="优先使用任务指定的模型；留空跟随智能体模型，智能体未配置时使用租户默认模型。修改后从下次执行生效。"
          >
            <Select
              placeholder="跟随智能体模型"
              allowClear
              showSearch
              optionFilterProp="label"
              notFoundContent="暂无可用模型，请先在模型管理中配置"
              options={[
                ...(editingJob?.model_id && !models.some(m => m.id === editingJob.model_id)
                  ? [{ value: editingJob.model_id, label: '原指定模型不可用，请重新选择或清空', disabled: true }]
                  : []),
                ...models.map(m => ({ value: m.id, label: `${m.name}${m.provider ? ` (${m.provider})` : ''}` })),
              ]}
            />
          </Form.Item>

          <Form.Item
            name="message"
            label="发送消息"
            tooltip="任务触发时发送给智能体的消息内容"
          >
            <TextArea rows={3} placeholder="例如：请生成今日的日报总结" />
          </Form.Item>

          <Form.Item
            name="cron_expr"
            label="Cron 表达式"
            tooltip="标准 5 字段 cron: 分 时 日 月 周。0/7=周日，1=周一；推荐 sun、mon-fri。北京时间 (UTC+8)。留空则使用单次执行时间。"
          >
            <Input placeholder="0 16 * * * (每天北京时间 16:00)" />
          </Form.Item>

          <Form.Item
            name="run_at"
            label="单次执行时间"
            tooltip="仅在不填 cron 表达式时生效。时间为北京时间 (UTC+8)。到期执行一次后自动停用。"
          >
            <Input type="datetime-local" />
          </Form.Item>

          <Form.Item
            name="channel_id"
            label="推送渠道"
            tooltip="绑定渠道后默认推送执行结果；任务明确要求的静默条件满足时不推送，后台仍保留执行摘要和静默原因。需先启用渠道并完成账号绑定。"
          >
            <Select
              placeholder="不推送（可选）"
              loading={recipientsLoading}
              onChange={id => {
                const accounts = bindings.filter(b => b.channel_id === id);
                form.setFieldValue('channel_binding_id', accounts.length === 1 ? accounts[0].id : undefined);
              }}
              allowClear
              showSearch
              optionFilterProp="label"
              notFoundContent={channels.length === 0 ? '暂无可用渠道，请先在渠道管理中绑定本人账号' : '无匹配结果'}
              options={channels.map((c) => ({
                value: c.id,
                label: `${c.name} (${c.channel_type})${c.matches_agent ? " · 当前智能体" : ""}`,
                disabled: c.status !== 'enabled',
              }))}
            />
          </Form.Item>

          {selectedChannel && (
            <Form.Item name="channel_binding_id" label="接收账号"
              rules={[{ validator: (_, id) => (id ? recipients.some(b => b.id === id) : recipients.length === 1)
                ? Promise.resolve() : Promise.reject(new Error('请选择有效的接收账号')) }]}>
              <Select loading={recipientsLoading} placeholder={recipients.length === 1 ? recipients[0].external_id : '选择本人绑定的账号'}
                options={recipients.map(b => ({ value: b.id, label: b.external_id }))} />
            </Form.Item>
          )}

          <Form.Item
            name="task_config_json"
            label="高级配置 (JSON)"
            tooltip="可选的额外 JSON 配置"
          >
            <TextArea rows={3} placeholder='留空即可，或输入 {"key": "value"}' />
          </Form.Item>

          <Form.Item name="is_active" label="启用" valuePropName="checked">
            <Switch />
          </Form.Item>
        </Form>
      </Modal>

      {/* Run logs Modal */}
      <Modal
        title={`运行记录${runsJob ? ` — ${runsJob.name}` : ''}`}
        open={runsOpen}
        onCancel={() => setRunsOpen(false)}
        footer={null}
        width={880}
      >
        <Table<CronJobRun>
          rowKey="id"
          loading={runsLoading}
          columns={runsColumns}
          dataSource={runs}
          size="small"
          pagination={{
            current: runsPage,
            pageSize: 10,
            total: runsTotal,
            showTotal: (t) => `共 ${t} 条`,
            onChange: onRunsPageChange,
          }}
          locale={{ emptyText: '暂无运行记录' }}
        />
      </Modal>
    </div>
  );
}
