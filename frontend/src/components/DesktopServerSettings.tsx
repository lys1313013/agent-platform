import { useId, useState } from 'react';
import { Button, Form, Input, Modal, Typography } from 'antd';
import { desktopBackendOrigin } from '@/lib/backendOrigin';

export default function DesktopServerSettings() {
  const inputId = useId();
  const [editing, setEditing] = useState(false);
  const [address, setAddress] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const desktop = desktopBackendOrigin ? window.aioDesktop : undefined;

  if (!desktop) return null;

  const open = () => {
    setAddress(desktop.backendOrigin);
    setError(null);
    setEditing(true);
  };

  const save = async () => {
    if (saving) return;
    setSaving(true);
    setError(null);
    try {
      const message = await desktop.saveBackendOrigin(address);
      if (message) setError(message);
      else setEditing(false);
    } catch {
      setError('无法保存服务器地址，请重试');
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="text-center">
      <Button type="link" onClick={open}>服务器地址</Button>
      <Typography.Text type="secondary" className="block break-all">{desktop.backendOrigin}</Typography.Text>
      <Modal
        title="配置服务器地址"
        open={editing}
        okText="保存并连接"
        cancelText="取消"
        onOk={save}
        onCancel={() => { if (!saving) setEditing(false); }}
        confirmLoading={saving}
        cancelButtonProps={{ disabled: saving }}
      >
        <Form layout="vertical" component={false}>
          <Form.Item
            label="服务器地址"
            htmlFor={inputId}
            validateStatus={error ? 'error' : undefined}
            help={error && <span id={inputId + '-error'}>{error}</span>}
          >
            <Input
              id={inputId}
              value={address}
              onChange={event => {
                setAddress(event.target.value);
                setError(null);
              }}
              onPressEnter={save}
              placeholder="https://agent.example.com"
              disabled={saving}
              autoComplete="off"
              spellCheck={false}
              aria-invalid={error ? true : undefined}
              aria-describedby={error ? inputId + '-error' : undefined}
            />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
