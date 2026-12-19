import { useEffect, useState } from 'react';
import { Alert, App, Button, Card, Modal, Select, Space, Tag } from 'antd';
import { Link } from 'react-router-dom';
import { localBrowserApi, type BrowserSelection, type BrowserState } from '@/lib/api/localBrowser';

interface Props {
  sessionId?: string | null;
  streaming?: boolean;
  available: boolean;
  deviceId?: string | null;
  onDeviceChange: (id: string | null) => void;
  onChange: (value: BrowserSelection | null) => void;
}
export default function LocalBrowserControl({ sessionId, streaming, available, deviceId, onDeviceChange, onChange }: Props) {
  const [open, setOpen] = useState(false);
  const [state, setState] = useState<BrowserState | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const { message, modal } = App.useApp();
  useEffect(() => {
    if (!available && !streaming) return;
    let live = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function refresh() {
      try {
        const result = sessionId ? await localBrowserApi.state(sessionId) : { enabled: available, devices: await localBrowserApi.devices(), sessions: [], pending: [] };
        if (live) {
          setState(result); setError('');
          timer = setTimeout(() => { void refresh(); }, open || streaming || result.sessions.length ? 2000 : 5000);
        }
      } catch (e) { if (live) { setState(null); setError(e instanceof Error ? e.message : '加载失败'); } }
    }
    void refresh();
    return () => { live = false; clearTimeout(timer); };
  }, [sessionId, available, streaming, open]);
  const trustedDevices = state?.devices.filter(d => d.persistent_authorized && d.online && !d.revoked) ?? [];
  const device = deviceId === undefined && trustedDevices.length === 1
    ? trustedDevices[0]
    : state?.devices.find(d => d.id === deviceId);
  const activeDeviceId = state?.enabled && device?.online && !device.revoked ? device.id : undefined;
  const persistent = !!device?.persistent_authorized;
  useEffect(() => {
    onChange(activeDeviceId ? { deviceId: activeDeviceId, persistent } : null);
  }, [activeDeviceId, persistent, onChange]);
  async function action(fn: () => Promise<unknown>) {
    setBusy(true);
    try { await fn(); if (sessionId) setState(await localBrowserApi.state(sessionId)); }
    catch (e) { message.error(e instanceof Error ? e.message : '操作失败'); }
    finally { setBusy(false); }
  }
  if (!available && !state?.sessions.length) return null;
  return <div className="mb-2 space-y-2">
    <Space wrap><Button size="small" color="default" variant="filled" onClick={() => setOpen(true)}>本地浏览器{activeDeviceId ? ` · ${device?.label}` : ''}</Button>
      {activeDeviceId && <Button size="small" disabled={streaming} onClick={() => onDeviceChange(null)}>停用本地浏览器</Button>}
      {state?.sessions.map(s => <Space key={s.id}><Tag>{s.state === 'active' ? '浏览器运行中' : s.state}</Tag><Button size="small" danger loading={busy} onClick={() => action(() => localBrowserApi.stop(s.id))}>停止浏览器</Button>
        {s.state === 'interrupted' && <Button size="small" onClick={() => modal.confirm({ title: '确认本地任务已清理', content: '请先断开扩展，并在本地核对操作结果、关闭遗留任务窗口。确认后才会释放设备占用，不会重放操作。', onOk: () => action(() => localBrowserApi.cleanup(s.id)) })}>确认已清理</Button>}</Space>)}
    </Space>
    {state?.pending.map(c => <Card key={c.id} size="small" title="智能体请求操作你的本地浏览器">
      <p>{c.operation === 'navigate' ? '打开网站' : '页面操作'} · 有效期至 {new Date(c.expires_at).toLocaleTimeString()}</p>
      <div className="mb-3 space-y-1 break-all">
        {c.operation === 'navigate' ? <p>网址：{String(c.payload.url ?? '')}</p> : <>
          <p>动作：{{ click: '点击', fill: '填写', select: '选择', press: '按键', scroll: '滚动' }[String(c.payload.action)] ?? String(c.payload.action)}</p>
          {c.payload.ref != null && <p>页面目标：{String(c.payload.ref)}（请对照本地页面确认）</p>}
          {c.payload.value !== '' && c.payload.value != null && <p className="whitespace-pre-wrap">内容：{String(c.payload.value)}</p>}
          {c.payload.action === 'scroll' && <p>垂直滚动：{String(c.payload.delta_y)} 像素</p>}
        </>}
      </div>
      <Space><Button type="primary" loading={busy} onClick={() => action(() => localBrowserApi.approve(c.id, true, c.payload_digest))}>允许这次操作</Button><Button danger disabled={busy} onClick={() => action(() => localBrowserApi.approve(c.id, false, c.payload_digest))}>拒绝</Button></Space>
    </Card>)}
    <Modal title="本地浏览器" open={open} onCancel={() => setOpen(false)} footer={null}>
      <div className="space-y-4">
        <p>仅控制本任务窗口。网页内容会发送给当前智能体的模型服务；聊天记录保留给你查看，不自动写入记忆、外部观测或其他工具。</p>
        <Link className="block" to="/local-browsers">管理 / 配对我的浏览器</Link>
        {error && <Alert type="error" title={error} />}
        {state && !state.enabled && <Alert type="info" title="请先在智能体的工具配置中启用本地浏览器工具。" />}
        <Select
          aria-label="选择本地浏览器"
          className="w-full"
          placeholder="选择在线浏览器"
          value={device?.id}
          disabled={streaming || !state?.enabled}
          onChange={id => { onDeviceChange(id); setOpen(false); }}
          options={state?.devices.map(d => ({
            value: d.id,
            label: `${d.label} · ${d.online ? '在线' : '离线'}${d.persistent_authorized ? ' · 持续授权' : ''}`,
            disabled: !d.online || d.revoked,
          }))}
        />
        {persistent
          ? <Alert type="info" title="此设备已持续授权" description="可直接打开任意公开网站，点击和输入免确认。登录、验证码和支付由你接管。" />
          : <p>选中设备后可直接打开任意公开 HTTP/HTTPS 网页。点击和填写等页面操作需确认。</p>}
      </div>
    </Modal>
  </div>;
}
