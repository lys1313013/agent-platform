import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Checkbox, Dropdown, Input, Modal, type MenuProps } from 'antd';
import { EllipsisOutlined } from '@ant-design/icons';
import { cloudBrowserApi, parseBrowserOrigins, type CloudBrowserSession } from '@/lib/api/cloudBrowser';
import { ApiError } from '@/lib/api/transport';
import CloudBrowserViewer from './CloudBrowserViewer';
import './CloudBrowserPanel.css';

const controlLabels = {
  agent: 'Agent 正在操作 · 只读',
  pausing: '正在暂停 Agent',
  waiting_user: '等待人工接管',
  human: '人工控制',
  resuming: '正在交还给 Agent',
};

const reasonLabels: Record<string, string> = {
  user_requested: '你请求了人工接管',
  login: '请在网页中登录',
  verification: '请在网页中完成验证',
  payment: '请在网页中核对并确认支付',
  site_authorization: '请确认需要补充授权的网站来源',
  other: 'Agent 请求人工协助',
  expired: '会话已到期',
  run_finished: 'Agent 已结束任务',
  user_stopped: '已停止浏览器',
  tool_closed: 'Agent 已关闭浏览器',
  handoff_failed: '浏览器交接失败',
  viewer_disconnected: '控制连接已断开',
  profile_revoked: '浏览器身份已删除',
};

function displayOrigin(value?: string | null): string | null {
  if (!value) return null;
  try {
    const url = new URL(value);
    return (url.protocol === 'https:' || url.protocol === 'http:') && url.origin === value ? value : null;
  } catch {
    return null;
  }
}

type Action = 'takeover' | 'return' | 'origins' | 'stop';

interface Props {
  session: CloudBrowserSession;
  visible?: boolean;
  readError: string | null;
  refresh: () => Promise<void>;
  adopt: (state: CloudBrowserSession) => void;
}

export default function CloudBrowserPanel({ session, visible = true, readError, refresh, adopt }: Props) {
  const [controlEpoch, setControlEpoch] = useState<number>();
  const [busy, setBusy] = useState<Action>();
  const [error, setError] = useState<string | null>(null);
  const [reviewedHandoff, setReviewedHandoff] = useState<string | null>(null);
  const [menuOpen, setMenuOpen] = useState(false);
  const [activeDialog, setDialog] = useState<'origins' | 'stop' | 'review'>();
  const [origins, setOrigins] = useState('');
  const [expiredDeadline, setExpiredDeadline] = useState<string>();
  const inFlight = useRef<AbortController>();
  const requestRef = useRef<{ key: string; id: string }>();
  useEffect(() => () => inFlight.current?.abort(), []);

  const preview = session.status === 'preview';
  const dialog = preview || !visible ? undefined : activeDialog;
  useEffect(() => {
    if (!visible) {
      setMenuOpen(false);
      setDialog(undefined);
    }
  }, [visible]);
  const previewDeadline = preview ? session.expires_at : null;
  useEffect(() => {
    if (!previewDeadline) return;
    const expire = () => {
      setExpiredDeadline(previewDeadline);
      void refresh();
    };
    const remaining = Date.parse(previewDeadline) - Date.now();
    if (remaining <= 0) {
      expire();
      return;
    }
    const timer = window.setTimeout(expire, remaining);
    return () => window.clearTimeout(timer);
  }, [previewDeadline, refresh]);

  const expired = !!previewDeadline
    && (expiredDeadline === previewDeadline || Date.parse(previewDeadline) <= Date.now());
  const allowed = (action: CloudBrowserSession['allowed_actions'][number]) => session.allowed_actions.includes(action)
    && (!preview || action === 'view' || action === 'stop')
    && (action !== 'origins' || !session.origins.includes('*'));
  const controlling = allowed('control') && (session.standalone || controlEpoch === session.control_epoch);
  const role = controlling ? 'control' : allowed('view') ? 'view' : null;
  const resultReviewed = !!session.handoff_id && reviewedHandoff === session.handoff_id;
  const ended = expired || session.status === 'closed' || session.status === 'failed';
  const currentOrigin = role === 'view' && session.control === 'agent' && !readError ? displayOrigin(session.origin) : null;
  const reason = expired ? reasonLabels.expired : session.reason ? reasonLabels[session.reason] : undefined;
  const label = session.status === 'reserved' ? '等待启动'
    : session.status === 'starting' ? '浏览器正在启动'
    : session.status === 'closing' ? '浏览器正在关闭'
    : ended ? '浏览器已结束'
    : session.standalone && controlling ? '手动浏览'
    : preview ? '任务已完成 · 只读'
    : session.control === 'human' && !controlling ? '人工处理中'
    : controlLabels[session.control];

  async function perform(action: Action) {
    if (inFlight.current) return;
    const controller = new AbortController();
    inFlight.current = controller;
    const { signal } = controller;
    setBusy(action);
    setError(null);
    const key = JSON.stringify([action, session.id, session.control_epoch, session.handoff_id, resultReviewed]);
    if (requestRef.current?.key !== key) requestRef.current = { key, id: crypto.randomUUID() };
    const requestId = requestRef.current.id;
    try {
      let state: CloudBrowserSession;
      switch (action) {
        case 'takeover':
          state = await cloudBrowserApi.takeover(session, requestId, signal);
          if (signal.aborted) return;
          if (state.control === 'human' && state.allowed_actions.includes('control')) {
            setControlEpoch(state.control_epoch);
          }
          break;
        case 'return':
          if (!session.handoff_id) return;
          state = await cloudBrowserApi.returnToAgent(session, requestId, resultReviewed, signal);
          setControlEpoch(undefined);
          break;
        case 'origins':
          state = await cloudBrowserApi.origins(session.id, parseBrowserOrigins(origins), signal);
          setOrigins('');
          break;
        case 'stop':
          state = await cloudBrowserApi.stop(session.id, signal);
          setControlEpoch(undefined);
          break;
      }
      if (!signal.aborted) {
        requestRef.current = undefined;
        setDialog(undefined);
        adopt(state);
        if (action === 'stop' && preview) void refresh();
      }
    } catch (cause) {
      if (signal.aborted) return;
      setError(cause instanceof ApiError && cause.status === 409
        ? '浏览器状态已变化或正在切换，请确认当前状态后重试。'
        : cause instanceof Error ? cause.message : '浏览器操作失败');
      await refresh();
    } finally {
      if (!signal.aborted) {
        inFlight.current = undefined;
        setBusy(undefined);
      }
    }
  }

  const disconnected = () => {
    if (controlling) setControlEpoch(undefined);
    void refresh();
  };

  const actionsDisabled = !!busy || !!readError;
  const closePreview = preview && !ended && allowed('stop') && (
    <Button size="small" disabled={actionsDisabled} loading={busy === 'stop'} onClick={() => void perform('stop')}>关闭预览</Button>
  );
  if (ended) return <>
    <div className="cloud-browser-toolbar">
      <span className="cloud-browser-toolbar-title">云端浏览器</span>
      <span className="cloud-browser-toolbar-status" role="status">{label}</span>
    </div>
    <div className="grid flex-1 place-content-center gap-2 p-3 text-center text-sm text-muted-foreground">
      {reason && <span>{reason}</span>}
      {session.profile_snapshot_status === 'not_saved' && <span role="status">本次登录状态未保存。</span>}
    </div>
  </>;

  const primary = controlling ? (allowed('return') ? 'return' : null) : (allowed('takeover') ? 'takeover' : null);
  const deadlineLabel = session.standalone ? '会话到期' : '接管截止';
  const deadline = session.expires_at && (session.control === 'human' || session.control === 'waiting_user')
    ? `${deadlineLabel} ${new Date(session.expires_at).toLocaleTimeString()}` : null;

  function openDialog(next: NonNullable<typeof dialog>) {
    setError(null);
    setDialog(next);
  }

  function requestReturn() {
    if (session.requires_review) openDialog('review');
    else void perform('return');
  }

  const details = [reason, deadline, currentOrigin ? `当前站点 ${currentOrigin}` : null].filter(Boolean);
  const menu: MenuProps['items'] = [
    ...(details.length ? [{
      key: 'details',
      type: 'group' as const,
      label: <div className="cloud-browser-menu-details">{details.map((detail) => <div key={detail}>{detail}</div>)}</div>,
      children: [],
    }] : []),
    ...(allowed('return') && primary !== 'return' ? [{
      key: 'return', label: '交还给 Agent', disabled: actionsDisabled, onClick: requestReturn,
    }] : []),
    ...(allowed('origins') ? [{
      key: 'origins', label: '补充网站来源', disabled: actionsDisabled, onClick: () => openDialog('origins'),
    }] : []),
    ...(!preview && allowed('stop') ? [{
      key: 'stop', label: '停止浏览器', danger: true, disabled: actionsDisabled, onClick: () => openDialog('stop'),
    }] : []),
  ];
  const dialogTitle = dialog === 'origins' ? '补充网站来源'
    : dialog === 'stop' ? '停止云端浏览器？' : '交还给 Agent';
  const dialogAction = dialog === 'review' ? 'return' : dialog;
  const dialogDisabled = actionsDisabled || (dialogAction ? !allowed(dialogAction) : true)
    || (dialog === 'review' && !resultReviewed) || (dialog === 'origins' && !origins.trim());

  return <>
    <div className="cloud-browser-toolbar" role="group" aria-label="云端浏览器工具">
      <div className="cloud-browser-toolbar-caption">
        <span className="cloud-browser-toolbar-title" title="云端浏览器">云端浏览器</span>
        <span className="cloud-browser-toolbar-status" role="status" title={label}>{label}</span>
      </div>
      <div className="cloud-browser-toolbar-actions">
        {primary === 'takeover' && <Button size="small" type="primary" disabled={actionsDisabled} loading={busy === 'takeover'} onClick={() => void perform('takeover')}>控制浏览器</Button>}
        {primary === 'return' && <Button size="small" type="primary" disabled={actionsDisabled} loading={busy === 'return'} onClick={requestReturn}>交还给 Agent</Button>}
        {(!preview || menu.length > 0) && <Dropdown menu={{ items: menu, onClick: () => setMenuOpen(false) }} trigger={['click']} placement="bottomRight" open={visible && menuOpen} onOpenChange={setMenuOpen}>
          <Button size="small" type="text" icon={<EllipsisOutlined />} aria-label="更多操作" disabled={menu.length === 0} />
        </Dropdown>}
        {closePreview}
      </div>
    </div>
    {!dialog && error && <Alert className="cloud-browser-error" type="error" message={error} closable onClose={() => setError(null)} />}
    {readError && <Alert className="cloud-browser-error" type="warning" message={readError} action={<Button size="small" onClick={() => void refresh()}>重试</Button>} />}
    {role ? <CloudBrowserViewer key={`${session.control_epoch}:${role}`} sessionId={session.id} epoch={session.control_epoch} role={role} onDisconnect={disconnected} reconnectable={session.standalone} />
      : <div className="grid min-h-20 flex-1 place-content-center p-3 text-center text-sm text-muted-foreground">{reason ?? '等待浏览器画面'}</div>}
    <Modal
      open={!!dialog}
      title={dialogTitle}
      okText={dialog === 'origins' ? '确认添加' : dialog === 'stop' ? '停止浏览器' : '交还给 Agent'}
      okButtonProps={{ danger: dialog === 'stop', disabled: dialogDisabled }}
      confirmLoading={!!dialogAction && busy === dialogAction}
      cancelButtonProps={{ disabled: !!busy }}
      onCancel={() => {
        if (!busy) {
          setDialog(undefined);
          setReviewedHandoff(null);
          setError(null);
        }
      }}
      onOk={() => { if (dialogAction && !dialogDisabled) void perform(dialogAction); }}
    >
      {dialog === 'origins' && <Input
        aria-label="补充的网站来源"
        placeholder="https://example.com"
        value={origins}
        disabled={actionsDisabled}
        onChange={(event) => setOrigins(event.target.value)}
        onPressEnter={() => { if (!dialogDisabled) void perform('origins'); }}
      />}
      {dialog === 'stop' && <p>{session.standalone ? '当前浏览器将关闭。' : '浏览器和本次任务将结束。'}</p>}
      {dialog === 'review' && <Checkbox checked={resultReviewed} disabled={actionsDisabled} onChange={(event) => setReviewedHandoff(event.target.checked ? session.handoff_id : null)}>
        我已在网页中核对上一次操作的结果
      </Checkbox>}
      {error && <Alert className="cloud-browser-error" type="error" message={error} />}
      {readError && <Alert className="cloud-browser-error" type="warning" message={readError} action={<Button size="small" onClick={() => void refresh()}>重试</Button>} />}
    </Modal>
  </>;
}
