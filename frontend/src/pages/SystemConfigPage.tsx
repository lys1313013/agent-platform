import { useState, useEffect, useCallback } from 'react';
import { ApiOutlined, CheckCircleOutlined, CloseCircleOutlined, SaveOutlined } from '@ant-design/icons';
import { Form, Button, Card, Typography, Skeleton, App, Input, Tag, Spin } from 'antd';
import { Navigate } from 'react-router-dom';
import { systemConfigApi, ragflowSettingsApi } from '@/lib/api';
import type { RagflowSettings } from '@/lib/api';
import { errorMessage, isFormValidationError } from '@/lib/errors';
import { useAuthStore } from '@/stores/authStore';

const { Text } = Typography;
const { TextArea } = Input;

export default function SystemConfigPage() {
  const role = useAuthStore((s) => s.role);
  return role === 'superadmin' ? <SystemConfigPageContent /> : <Navigate to="/" replace />;
}

function SystemConfigPageContent() {
  const { message } = App.useApp();
  const [form] = Form.useForm();
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [defaultPrompt, setDefaultPrompt] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const cfg = await systemConfigApi.getAutoTitle();
      setDefaultPrompt(cfg.default_prompt);
      form.setFieldsValue({
        prompt: cfg.prompt,
      });
    } catch {
      message.error('加载配置失败');
    } finally {
      setLoading(false);
    }
  }, [form, message]);

  useEffect(() => {
    load();
  }, [load]);

  const handleSave = async () => {
    if (loading || saving) return;
    const values = await form.validateFields();
    setSaving(true);
    try {
      await systemConfigApi.updateAutoTitle({
        prompt: values.prompt ?? '',
      });
      message.success('已保存');
    } catch {
      message.error('保存失败');
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="mx-auto w-full max-w-3xl p-6">
      <RagflowSettingsCard />
      <Card
        title="自动总结会话标题"
        extra={
          <Button
            type="primary"
            icon={<SaveOutlined />}
            loading={saving}
            disabled={loading}
            onClick={handleSave}
          >
            保存
          </Button>
        }
      >
        {loading && <Skeleton active paragraph={{ rows: 6 }} />}
        <Form form={form} layout="vertical" hidden={loading}>
          <p className="mb-4 text-sm text-muted-foreground">全平台使用此提示词。各租户的标题模型由租户管理员在租户设置中选择。</p>
          <Form.Item
            name="prompt"
            label="标题生成提示词"
            extra={
              <Text type="secondary">
                提示词中可使用 {'{message}'} 占位符引用用户的首条消息
              </Text>
            }
            rules={[{ required: true, message: '请输入提示词' }]}
          >
            <TextArea rows={10} placeholder={defaultPrompt} />
          </Form.Item>

          <Form.Item label={null}>
            <Button onClick={() => form.setFieldsValue({ prompt: defaultPrompt })}>
              恢复默认提示词
            </Button>
          </Form.Item>
        </Form>
      </Card>
    </div>
  );
}

function RagflowSettingsCard() {
  const { message } = App.useApp();
  // ---- RAGFlow settings ----
  const [settings, setSettings] = useState<RagflowSettings>({ base_url: '', has_api_key: false });
  const [settingsLoading, setSettingsLoading] = useState(true);
  const [settingsForm] = Form.useForm();
  const [settingsSaving, setSettingsSaving] = useState(false);

  const fetchSettings = useCallback(async () => {
    setSettingsLoading(true);
    try {
      const ragSettings = await ragflowSettingsApi.get();
      setSettings(ragSettings);
      settingsForm.setFieldsValue({
        base_url: ragSettings.base_url,
        api_key: '',
      });
    } catch (err) {
      message.error(`加载数据失败：${errorMessage(err)}`);
    } finally {
      setSettingsLoading(false);
    }
  }, [message, settingsForm]);

  useEffect(() => { void fetchSettings(); }, [fetchSettings]);

  // ---- Save RAGFlow settings ----
  const handleSaveSettings = async () => {
    if (settingsSaving || settingsLoading) return;
    try {
      const values = await settingsForm.validateFields();
      setSettingsSaving(true);
      const payload: { base_url?: string; api_key?: string } = {};
      if (values.base_url !== undefined) payload.base_url = values.base_url;
      if (values.api_key) payload.api_key = values.api_key;
      const updated = await ragflowSettingsApi.update(payload);
      setSettings(updated);
      settingsForm.setFieldsValue({ api_key: '' });
      message.success('RAGFlow 配置已保存');
    } catch (err) {
      if (isFormValidationError(err)) return;
      message.error(errorMessage(err, '保存失败'));
    } finally {
      setSettingsSaving(false);
    }
  };

  return (
    <Card
      title={
        <div className="flex items-center gap-2">
          <ApiOutlined />
          <span>RAGFlow 全局配置</span>
          {settings.has_api_key ? (
            <Tag color="success" icon={<CheckCircleOutlined />}>已配置</Tag>
          ) : (
            <Tag color="warning" icon={<CloseCircleOutlined />}>未配置 API Key</Tag>
          )}
        </div>
      }
      className="mb-6"
    >
      {settingsLoading && (
        <div className="py-8 flex items-center justify-center">
          <Spin size="large" />
        </div>
      )}
        <Form form={settingsForm} layout="vertical" className="max-w-2xl" hidden={settingsLoading}>
          <Form.Item
            name="base_url"
            label="服务地址 (Base URL)"
            tooltip="RAGFlow 服务的访问地址，例如 http://localhost:9380"
          >
            <Input placeholder="http://localhost:9380" />
          </Form.Item>

          <Form.Item
            name="api_key"
            label={`API 密钥 ${settings.has_api_key ? '(留空保持不变)' : ''}`}
            tooltip="RAGFlow 的 API Key，用于认证访问"
          >
            <Input.Password
              placeholder={settings.has_api_key ? '输入新密钥以更新（留空保持不变）' : '输入 RAGFlow API Key'}
            />
          </Form.Item>

          <Button
            type="primary"
            icon={<SaveOutlined />}
            onClick={handleSaveSettings}
            loading={settingsSaving}
          >
            保存配置
          </Button>
        </Form>
    </Card>
  );
}
