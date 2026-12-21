import { ResourceScope, ResourceFilter } from '@/components/ResourceScope';
import { matchesScope, resourceScope } from '@/lib/resourceScope';
import { errorMessage, isFormValidationError } from '@/lib/errors';
import { useState, useEffect, useCallback } from 'react';
import {
  ApiOutlined,
  PlusOutlined,
  EditOutlined,
  DeleteOutlined,
  ThunderboltOutlined,
  CheckCircleOutlined,
  CloseCircleOutlined,
} from '@ant-design/icons';
import {
  Form,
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
  Switch,
  InputNumber,
  Empty,
  Tooltip,
  Collapse,
} from 'antd';
import { remoteToolsApi } from '@/lib/api';
import type { RemoteTool, RemoteToolCreate, AuthType } from '@/lib/types';
import { useAuthStore } from '@/stores/authStore';
import { Navigate } from 'react-router-dom';
import { cn } from '@/lib/utils';

const { Text } = Typography;
const { TextArea } = Input;
const { Option } = Select;

// HTTP method display metadata
const METHOD_META: Record<string, { color: string }> = {
  GET: { color: 'green' },
  POST: { color: 'blue' },
  PUT: { color: 'orange' },
  DELETE: { color: 'red' },
  PATCH: { color: 'purple' },
};

// Auth type display metadata
const AUTH_META: Record<string, { label: string; color: string }> = {
  none: { label: '无认证', color: 'default' },
  bearer: { label: 'Bearer Token', color: 'blue' },
  api_key: { label: 'API Key', color: 'cyan' },
  basic: { label: 'Basic Auth', color: 'geekblue' },
  custom_header: { label: '自定义 Header', color: 'purple' },
};

type RemoteToolForm = Omit<RemoteToolCreate, 'visibility' | 'parameters_schema' | 'body_template' | 'headers' | 'auth_config'> & {
  visibility?: 'private' | 'tenant' | 'public';
  parameters_schema?: string;
  body_template?: string;
  headers?: string;
  auth_token?: string;
  auth_key?: string;
  auth_username?: string;
  auth_password?: string;
  auth_header_name?: string;
  auth_custom_headers?: string;
};

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function parseObject(text: string): Record<string, unknown> {
  let value: unknown;
  try { value = JSON.parse(text); }
  catch { throw new Error('JSON 格式不正确'); }
  if (!isObject(value)) throw new Error('需要 JSON 对象');
  return value;
}

function parseHeaders(text: string): Record<string, string> {
  const headers: Record<string, string> = {};
  for (const [name, value] of Object.entries(parseObject(text))) {
    if (typeof value !== 'string') throw new Error('Header 的值必须是字符串');
    headers[name] = value;
  }
  return headers;
}

function testParameters(schema?: RemoteTool['parameters_schema']) {
  const properties = schema?.properties;
  const required = Array.isArray(schema?.required) ? schema.required : [];
  return Object.entries(isObject(properties) ? properties : {}).map(([key, entry]) => {
    const property = isObject(entry) ? entry : {};
    return {
      key,
      required: required.includes(key),
      type: typeof property.type === 'string' ? property.type : '',
      description: typeof property.description === 'string' ? property.description : '',
      initial: property.default == null ? '' : String(property.default),
    };
  });
}

export default function RemoteToolManagementPage() {
  const canUse = useAuthStore((s) => s.permissions.includes('resources.own'));
  return canUse ? <RemoteToolManagementPageContent /> : <Navigate to="/" replace />;
}

function RemoteToolManagementPageContent() {
  const { message } = App.useApp();

  // ---- List state ----
  const [tools, setTools] = useState<RemoteTool[]>([]);
  const [scope, setScope] = useState('all');
  const visibleItems = tools.filter(item => matchesScope(item, scope));
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [togglingId, setTogglingId] = useState<string | null>(null);

  // ---- Edit/Create modal ----
  const [modalOpen, setModalOpen] = useState(false);
  const [editingTool, setEditingTool] = useState<RemoteTool | null>(null);
  const [form] = Form.useForm<RemoteToolForm>();
  const [authType, setAuthType] = useState<AuthType>('none');

  // ---- Test modal ----
  const [testModalOpen, setTestModalOpen] = useState(false);
  const [testTool, setTestTool] = useState<RemoteTool | null>(null);
  const [testForm] = Form.useForm<Record<string, string | boolean>>();
  const [testResult, setTestResult] = useState<{ success: boolean; body: string; error: string | null } | null>(null);
  const [testLoading, setTestLoading] = useState(false);

  // ---- Data fetching ----
  const fetchData = useCallback(async () => {
    setLoading(true);
    try {
      const data = await remoteToolsApi.list();
      setTools(data);
    } catch (err) {
      message.error(`加载远程工具失败：${errorMessage(err)}`);
    } finally {
      setLoading(false);
    }
  }, [message]);

  useEffect(() => { fetchData(); }, [fetchData]);

  // ---- Modal open/close ----
  const openModal = (tool?: RemoteTool) => {
    if (tool) {
      setEditingTool(tool);
      form.setFieldsValue({
        visibility: tool.tenant_owned ? 'public' : tool.visibility,
        name: tool.configured_name ?? tool.name,
        label: tool.label,
        description: tool.description,
        method: tool.method,
        url_template: tool.url_template,
        parameters_schema: JSON.stringify(tool.parameters_schema, null, 2),
        headers: tool.headers ? JSON.stringify(tool.headers, null, 2) : '',
        auth_type: tool.auth_type,
        auth_token: '',
        auth_header_name: tool.auth_config_masked?.header_name as string || '',
        auth_key: '',
        auth_username: '',
        auth_password: '',
        auth_custom_headers: '',
        body_template: tool.body_template ? JSON.stringify(tool.body_template, null, 2) : '',
        response_extract: tool.response_extract || '',
        timeout: tool.timeout,
        is_active: tool.is_active,
      });
      setAuthType(tool.auth_type);
    } else {
      setEditingTool(null);
      form.resetFields();
      form.setFieldsValue({
        method: 'POST',
        auth_type: 'none',
        timeout: 30,
        is_active: true,
        parameters_schema: '{\n  "type": "object",\n  "properties": {},\n  "required": []\n}',
      });
      setAuthType('none');
    }
    setModalOpen(true);
  };

  // ---- Build auth_config from form values ----
  const buildAuthConfig = (values: RemoteToolForm): Record<string, unknown> | undefined => {
    switch (values.auth_type) {
      case 'bearer':
        return values.auth_token ? { token: values.auth_token } : undefined;
      case 'api_key':
        return {
          header_name: values.auth_header_name || 'X-API-Key',
          key: values.auth_key || '',
        };
      case 'basic':
        return {
          username: values.auth_username || '',
          password: values.auth_password || '',
        };
      case 'custom_header': {
        if (!values.auth_custom_headers?.trim()) return undefined;
        try {
          return { headers: parseHeaders(values.auth_custom_headers) };
        } catch {
          throw new Error('自定义 Header JSON 格式不正确');
        }
      }
      default:
        return undefined;
    }
  };

  // ---- Save (create or update) ----
  const handleSave = async () => {
    if (saving) return;
    try {
      const values = await form.validateFields();
      setSaving(true);

      // Parse JSON fields
      let parametersSchema: Record<string, unknown>;
      try {
        parametersSchema = values.parameters_schema?.trim() ? parseObject(values.parameters_schema) : { type: 'object', properties: {} };
      } catch (e) {
        message.error(`参数 Schema ${errorMessage(e)}`);
        return;
      }

      let headers: Record<string, string> | null = null;
      if (values.headers?.trim()) {
        try {
          headers = parseHeaders(values.headers);
        } catch (e) {
          message.error(`Headers ${errorMessage(e)}`);
          return;
        }
      }

      let bodyTemplate: Record<string, unknown> | null = null;
      if (values.body_template?.trim()) {
        try {
          bodyTemplate = parseObject(values.body_template);
        } catch (e) {
          message.error(`请求体模板 ${errorMessage(e)}`);
          return;
        }
      }

      let authConfig: Record<string, unknown> | null = null;
      try {
        authConfig = buildAuthConfig(values) ?? null;
      } catch (e) {
        message.error(errorMessage(e));
        return;
      }

      // For update: only send auth_config if user provided new values
      if (editingTool && !values.auth_token && !values.auth_key && !values.auth_password && !values.auth_custom_headers) {
        authConfig = null;
      }

      const payload: RemoteToolCreate = {
        ...resourceScope(values.visibility ?? 'private', !!editingTool),
        name: values.name,
        label: values.label,
        description: values.description,
        method: values.method,
        url_template: values.url_template,
        parameters_schema: parametersSchema,
        headers,
        auth_type: values.auth_type,
        auth_config: authConfig,
        body_template: bodyTemplate,
        response_extract: values.response_extract || null,
        timeout: values.timeout,
        is_active: values.is_active,
      };

      if (editingTool) {
        await remoteToolsApi.update(editingTool.id, payload);
        message.success('远程工具已更新');
      } else {
        await remoteToolsApi.create(payload);
        message.success('远程工具已创建');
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

  // ---- Delete ----
  const handleDelete = async (id: string) => {
    setDeletingId(id);
    try {
      await remoteToolsApi.delete(id);
      message.success('远程工具已删除');
      fetchData();
    } catch (err) {
      message.error(`删除失败：${errorMessage(err)}`);
    } finally {
      setDeletingId(null);
    }
  };

  // ---- Toggle active ----
  const handleToggle = async (id: string) => {
    setTogglingId(id);
    try {
      await remoteToolsApi.toggle(id);
      message.success('状态已更新');
      fetchData();
    } catch (err) {
      message.error(`操作失败：${errorMessage(err)}`);
    } finally {
      setTogglingId(null);
    }
  };

  // ---- Test modal ----
  const openTestModal = (tool: RemoteTool) => {
    setTestTool(tool);
    setTestResult(null);
    setTestLoading(false);
    // Build form fields from parameters_schema
    const defaults = Object.fromEntries(testParameters(tool.parameters_schema).map(({ key, initial }) => [key, initial]));
    testForm.resetFields();
    testForm.setFieldsValue(defaults);
    setTestModalOpen(true);
  };

  const handleTest = async () => {
    if (!testTool) return;
    try {
      const values = await testForm.validateFields();
      setTestLoading(true);
      setTestResult(null);

      // Convert empty strings to proper types based on schema
      const parameters = testParameters(testTool.parameters_schema);
      const args: Record<string, unknown> = {};
      for (const { key, type } of parameters) {
        const value = values[key];
        if (value === '' || value === undefined) continue;
        if (type === 'number' || type === 'integer') {
          args[key] = Number(value);
        } else if (type === 'boolean') {
          args[key] = value === 'true' || value === true;
        } else {
          args[key] = value;
        }
      }

      const result = await remoteToolsApi.test(testTool.id, args);
      setTestResult({
        success: result.success,
        body: result.response_body || '',
        error: result.error,
      });
    } catch (err) {
      if (isFormValidationError(err)) return;
      setTestResult({
        success: false,
        body: '',
        error: errorMessage(err, '测试失败'),
      });
    } finally {
      setTestLoading(false);
    }
  };

  return (
    <div className="flex-1 overflow-y-auto">
      <div className="page-content">
        {/* Header */}
        <div className="mb-6 flex flex-wrap items-start justify-between gap-4">
          <div>
            <h1 className="text-2xl font-bold flex items-center gap-2">
              <ApiOutlined className="text-primary" />
              远程工具管理
            </h1>
            <Text type="secondary">
              配置 REST API 端点为 Agent 可调用工具，无需编写代码，无需 MCP 协议
            </Text>
          </div>
          <Button type="primary" icon={<PlusOutlined />} onClick={() => openModal()}>
            添加远程工具
          </Button>
        </div>

        <div className="mb-4"><ResourceFilter value={scope} onChange={setScope} /></div>
        {/* Empty state */}
        {loading ? (
          <div className="flex items-center justify-center py-24">
            <Spin size="large" />
          </div>
        ) : visibleItems.length === 0 ? (
          <Card>
            <Empty description="暂无远程工具，请添加 REST API 端点以扩展 Agent 的工具能力。" image={Empty.PRESENTED_IMAGE_SIMPLE}>
              <Button type="primary" icon={<PlusOutlined />} onClick={() => openModal()}>
                添加远程工具
              </Button>
            </Empty>
          </Card>
        ) : (
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            {visibleItems.map((tool) => {
              const methodInfo = METHOD_META[tool.method] || METHOD_META.GET;
              const authInfo = AUTH_META[tool.auth_type] || AUTH_META.none;
              return (
                <Card
                  key={tool.id}
                  className={cn(
                    'transition-all',
                    !tool.is_active && 'opacity-60',
                  )}
                  title={
                    <div className="flex items-center gap-2">
                      <ApiOutlined />
                      <span className="font-semibold">{tool.label}</span>
                      <span className="font-mono text-xs text-muted-foreground">({tool.configured_name ?? tool.name})</span>
                      <Tag color={methodInfo.color}>{tool.method}</Tag>
                      {tool.can_edit && <Tag color={authInfo.color}>{authInfo.label}</Tag>}
                    </div>
                  }
                  extra={tool.can_edit && (
                    <Space size={4}>
                      <Tooltip title="测试调用">
                        <Button
                          type="text"
                          size="small"
                          icon={<ThunderboltOutlined />}
                          onClick={() => openTestModal(tool)}
                        />
                      </Tooltip>
                      <Tooltip title={tool.is_active ? '禁用' : '启用'}>
                        <Button
                          type="text"
                          size="small"
                          icon={tool.is_active ? <CheckCircleOutlined className="text-green-500" /> : <CloseCircleOutlined />}
                          onClick={() => handleToggle(tool.id)}
                          loading={togglingId === tool.id}
                        />
                      </Tooltip>
                      <Tooltip title="编辑">
                        <Button
                          type="text"
                          size="small"
                          icon={<EditOutlined />}
                          onClick={() => openModal(tool)}
                        />
                      </Tooltip>
                      <Popconfirm
                        title="删除远程工具？"
                        description="删除后 Agent 将无法调用该工具。"
                        onConfirm={() => handleDelete(tool.id)}
                        okText="删除"
                        okType="danger"
                        cancelText="取消"
                        okButtonProps={{ loading: deletingId === tool.id }}
                      >
                        <Tooltip title="删除">
                          <Button type="text" size="small" danger icon={<DeleteOutlined />} />
                        </Tooltip>
                      </Popconfirm>
                    </Space>
                  )}
                >
                  <Tag className="mb-3">{tool.tenant_owned ? '租户公共' : tool.visibility === 'tenant'
                    ? (tool.can_edit ? '我已共享' : '租户共享 · 仅使用') : '仅自己可用'}</Tag>
                  <div className="space-y-2 text-sm">
                    {/* Description */}
                    <div className="flex items-start gap-2">
                      <Text type="secondary" className="w-20 shrink-0">描述</Text>
                      <Text className="text-xs line-clamp-2">{tool.description}</Text>
                    </div>

                    {/* URL */}
                    <div className="flex items-start gap-2">
                      <Text type="secondary" className="w-20 shrink-0">URL</Text>
                      <Text className="font-mono text-xs truncate" code>
                        {tool.url_template || '由共享者管理'}
                      </Text>
                    </div>

                    {/* Timeout */}
                    <div className="flex items-center gap-2">
                      <Text type="secondary" className="w-20 shrink-0">超时</Text>
                      <Text>{tool.timeout}s</Text>
                    </div>

                    {/* Response extract */}
                    {tool.response_extract && (
                      <div className="flex items-center gap-2">
                        <Text type="secondary" className="w-20 shrink-0">响应提取</Text>
                        <Text className="font-mono text-xs" code>{tool.response_extract}</Text>
                      </div>
                    )}

                    {/* Parameters Schema */}
                    <details className="mt-2">
                      <summary className="cursor-pointer text-xs text-muted-foreground hover:text-foreground transition-colors">
                        参数 Schema
                      </summary>
                      <pre className="mt-1 text-xs font-mono whitespace-pre-wrap break-all bg-muted/50 p-2 rounded max-h-40 overflow-y-auto">
                        {JSON.stringify(tool.parameters_schema, null, 2)}
                      </pre>
                    </details>
                  </div>
                </Card>
              );
            })}
          </div>
        )}

        {/* ---- Create/Edit Modal ---- */}
        <Modal
          title={editingTool ? '编辑远程工具' : '添加远程工具'}
          open={modalOpen}
          onOk={handleSave}
          onCancel={() => setModalOpen(false)}
          confirmLoading={saving}
          destroyOnHidden
          width={720}
          okText="保存"
          cancelText="取消"
        >
          <Form
            form={form}
            layout="vertical"
            initialValues={{
              method: 'POST',
              auth_type: 'none',
              timeout: 30,
              is_active: true,
              parameters_schema: '{\n  "type": "object",\n  "properties": {},\n  "required": []\n}',
            }}
            className="mt-4"
          >
            <ResourceScope editing={!!editingTool} tenantOwned={editingTool?.tenant_owned} />
            {/* Section 1: Basic Info */}
            <Collapse
              defaultActiveKey={['basic', 'params', 'request', 'auth']}
              ghost
              items={[
                {
                  key: 'basic',
                  label: <Text strong>基本信息</Text>,
                  children: (
                    <>
                      <Form.Item
                        name="name"
                        label="工具标识"
                        rules={[
                          { required: true, message: '请输入工具标识' },
                          { pattern: /^[a-zA-Z0-9_-]+$/, message: '仅支持字母、数字、下划线、短横线' },
                        ]}
                        tooltip="平台自动添加独立前缀，调用名称最多保留标识的前 50 个字符"
                      >
                        <Input placeholder="例如：voucher_ocr" />
                      </Form.Item>

                      <Form.Item
                        name="label"
                        label="显示名称"
                        rules={[{ required: true, message: '请输入显示名称' }]}
                        tooltip="在管理界面和工具列表中显示的中文名称"
                      >
                        <Input placeholder="例如：凭证识别" />
                      </Form.Item>

                      <Form.Item
                        name="description"
                        label="工具描述"
                        rules={[{ required: true, message: '请输入工具描述' }]}
                        tooltip="指导 LLM 何时调用此工具"
                      >
                        <TextArea rows={2} placeholder="例如：对凭证图片进行 OCR 识别，提取关键字段" />
                      </Form.Item>

                      <div className="flex gap-4">
                        <Form.Item
                          name="method"
                          label="HTTP 方法"
                          rules={[{ required: true }]}
                          className="w-40"
                        >
                          <Select>
                            <Option value="GET"><Tag color="green">GET</Tag></Option>
                            <Option value="POST"><Tag color="blue">POST</Tag></Option>
                            <Option value="PUT"><Tag color="orange">PUT</Tag></Option>
                            <Option value="DELETE"><Tag color="red">DELETE</Tag></Option>
                            <Option value="PATCH"><Tag color="purple">PATCH</Tag></Option>
                          </Select>
                        </Form.Item>

                        <Form.Item
                          name="url_template"
                          label="URL 模板"
                          rules={[{ required: true, message: '请输入 URL' }]}
                          tooltip="支持 {变量名} 路径变量，如 https://api.example.com/users/{user_id}"
                          className="flex-1"
                        >
                          <Input placeholder="https://api.example.com/v1/resource" />
                        </Form.Item>
                      </div>
                    </>
                  ),
                },
                {
                  key: 'params',
                  label: <Text strong>参数定义</Text>,
                  children: (
                    <Form.Item
                      name="parameters_schema"
                      label="JSON Schema"
                      tooltip="定义 LLM 需要传入的参数，JSON Schema 格式"
                    >
                      <TextArea
                        rows={8}
                        placeholder={'{\n  "type": "object",\n  "properties": {\n    "image_url": {\n      "type": "string",\n      "description": "图片 URL"\n    }\n  },\n  "required": ["image_url"]\n}'}
                        className="font-mono text-xs"
                      />
                    </Form.Item>
                  ),
                },
                {
                  key: 'request',
                  label: <Text strong>请求配置</Text>,
                  children: (
                    <>
                      <Form.Item
                        name="headers"
                        label="静态请求头 (JSON)"
                        tooltip='可选，格式 {"Accept": "application/json"}'
                      >
                        <TextArea
                          rows={2}
                          placeholder='{"Accept": "application/json"}'
                          className="font-mono text-xs"
                        />
                      </Form.Item>

                      <Form.Item
                        name="body_template"
                        label="请求体模板 (JSON)"
                        tooltip="支持 {{变量名}} 插值，留空则将参数直接作为请求体"
                      >
                        <TextArea
                          rows={6}
                          placeholder={'{\n  "model": "my-model",\n  "messages": [\n    {\n      "role": "user",\n      "content": "{{content}}"\n    }\n  ]\n}'}
                          className="font-mono text-xs"
                        />
                      </Form.Item>

                      <Form.Item
                        name="response_extract"
                        label="响应提取 (JSONPath)"
                        tooltip="只返回指定路径的内容，如 $.choices[0].message.content"
                      >
                        <Input placeholder="$.data 或 $.choices[0].message.content" />
                      </Form.Item>
                    </>
                  ),
                },
                {
                  key: 'auth',
                  label: <Text strong>认证与安全</Text>,
                  children: (
                    <>
                      <Form.Item
                        name="auth_type"
                        label="认证类型"
                      >
                        <Select onChange={(v: AuthType) => setAuthType(v)}>
                          <Option value="none">无认证</Option>
                          <Option value="bearer">Bearer Token</Option>
                          <Option value="api_key">API Key (自定义 Header)</Option>
                          <Option value="basic">Basic Auth</Option>
                          <Option value="custom_header">自定义 Header</Option>
                        </Select>
                      </Form.Item>

                      {authType === 'bearer' && (
                        <Form.Item
                          name="auth_token"
                          label="Token"
                          tooltip="将自动注入 Authorization: Bearer {token}"
                        >
                          <Input.Password placeholder={editingTool ? '留空保持原值不变' : '输入 Bearer Token'} />
                        </Form.Item>
                      )}

                      {authType === 'api_key' && (
                        <>
                          <Form.Item
                            name="auth_header_name"
                            label="Header 名称"
                            tooltip="API Key 对应的 Header 名称"
                          >
                            <Input placeholder="X-API-Key" />
                          </Form.Item>
                          <Form.Item
                            name="auth_key"
                            label="API Key"
                          >
                            <Input.Password placeholder={editingTool ? '留空保持原值不变' : '输入 API Key'} />
                          </Form.Item>
                        </>
                      )}

                      {authType === 'basic' && (
                        <>
                          <Form.Item
                            name="auth_username"
                            label="用户名"
                          >
                            <Input placeholder="用户名" />
                          </Form.Item>
                          <Form.Item
                            name="auth_password"
                            label="密码"
                          >
                            <Input.Password placeholder={editingTool ? '留空保持原值不变' : '密码'} />
                          </Form.Item>
                        </>
                      )}

                      {authType === 'custom_header' && (
                        <Form.Item
                          name="auth_custom_headers"
                          label="自定义 Header (JSON)"
                          tooltip='格式 {"X-Token": "xxx", "X-Org-Id": "123"}'
                        >
                          <TextArea
                            rows={3}
                            placeholder='{"X-Token": "xxx"}'
                            className="font-mono text-xs"
                          />
                        </Form.Item>
                      )}

                      <div className="flex gap-4">
                        <Form.Item
                          name="timeout"
                          label="超时时间 (秒)"
                          className="w-40"
                        >
                          <InputNumber min={5} max={600} className="w-full" />
                        </Form.Item>

                        <Form.Item
                          name="is_active"
                          label="启用"
                          valuePropName="checked"
                        >
                          <Switch />
                        </Form.Item>
                      </div>
                    </>
                  ),
                },
              ]}
            />
          </Form>
        </Modal>

        {/* ---- Test Modal ---- */}
        <Modal
          title={
            <div className="flex items-center gap-2">
              <ThunderboltOutlined />
              <span>测试: {testTool?.name}</span>
              <Tag color={METHOD_META[testTool?.method || 'GET']?.color}>{testTool?.method}</Tag>
            </div>
          }
          open={testModalOpen}
          onCancel={() => setTestModalOpen(false)}
          footer={null}
          width={700}
        >
          <div className="mt-4 space-y-4">
            <div className="p-2 bg-muted/50 rounded-md">
              <Text type="secondary" className="text-xs font-mono">{testTool?.url_template}</Text>
            </div>

            <Form form={testForm} layout="vertical">
              {testParameters(testTool?.parameters_schema).map(({ key, type, description, required }) => (
                <Form.Item
                  key={key}
                  name={key}
                  label={
                    <span>
                      <code className="font-mono">{key}</code>
                      {required && <span className="text-red-500 ml-1">*</span>}
                    </span>
                  }
                  tooltip={description}
                  rules={required ? [{ required: true, message: `${key} 为必填` }] : []}
                >
                  <Input placeholder={description || type || ''} />
                </Form.Item>
              ))}
            </Form>

            <Button
              type="primary"
              icon={<ThunderboltOutlined />}
              loading={testLoading}
              onClick={handleTest}
              block
            >
              发送测试请求
            </Button>

            {testResult && (
              <div className={cn(
                'p-4 rounded-lg border',
                testResult.success
                  ? 'bg-green-50 dark:bg-green-950/20 border-green-200 dark:border-green-900'
                  : 'bg-red-50 dark:bg-red-950/20 border-red-200 dark:border-red-900',
              )}>
                <div className="flex items-center gap-2 mb-2">
                  {testResult.success
                    ? <CheckCircleOutlined className="text-green-600" />
                    : <CloseCircleOutlined className="text-red-600" />
                  }
                  <Text strong={!testResult.success} type={testResult.success ? undefined : 'danger'}>
                    {testResult.success ? '请求成功' : '请求失败'}
                  </Text>
                </div>
                <pre className="text-xs font-mono whitespace-pre-wrap break-all max-h-60 overflow-y-auto bg-background/50 p-2 rounded">
                  {testResult.success ? testResult.body : testResult.error}
                </pre>
              </div>
            )}
          </div>
        </Modal>
      </div>
    </div>
  );
}
