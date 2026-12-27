import { useId, useState } from 'react';
import { Alert, Button, Form, Input, Typography } from 'antd';

export default function DesktopServerSettings({ settings }: { settings: NonNullable<Window['agentDesktopSettings']> }) {
  const inputId = useId();
  const [address, setAddress] = useState(settings.backendOrigin);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(() =>
    new URLSearchParams(window.location.search).get('connection') === 'failed'
      ? '暂时无法打开服务器网页。请检查服务地址和网络后重试。'
      : null,
  );

  const save = async () => {
    if (saving) return;
    setSaving(true);
    setError(null);
    try {
      setError(await settings.saveBackendOrigin(address));
    } catch {
      setError('无法保存服务器地址，请重试');
    } finally {
      setSaving(false);
    }
  };

  return (
    <main className="flex min-h-screen items-center justify-center bg-background px-6 py-8">
      <div className="w-full max-w-sm">
        <Typography.Title level={3}>配置服务器地址</Typography.Title>
        {error && <Alert className="mb-4" type="error" showIcon title={error} />}
        <Form layout="vertical" onFinish={save}>
          <Form.Item label="服务器地址" htmlFor={inputId}>
            <Input
              id={inputId}
              value={address}
              onChange={event => {
                setAddress(event.target.value);
                setError(null);
              }}
              placeholder="https://agent.example.com"
              disabled={saving}
              autoComplete="off"
              spellCheck={false}
            />
          </Form.Item>
          <Button type="primary" htmlType="submit" loading={saving} block>保存并连接</Button>
        </Form>
      </div>
    </main>
  );
}
