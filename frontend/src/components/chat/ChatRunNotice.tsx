import { Alert, Button } from 'antd';
import type { ChatRunInfo } from '@/lib/api';

export default function ChatRunNotice({ run, stopping, onResume }: {
  run: ChatRunInfo | null;
  stopping: boolean;
  onResume: () => void;
}) {
  if (!run || run.status === 'completed' || run.status === 'browser_handoff') return null;
  if (run.status === 'running' && !stopping) return null;
  const toolReview = run.status !== 'running' && run.uncertain_tools.length > 0
    ? `以下工具没有确定的成功结果：${[...new Set(run.uncertain_tools)].join('、')}。请先核对外部操作结果，再发送消息说明下一步；不能自动重试。`
    : undefined;
  const resume = run.can_resume && !stopping
    ? <Button size="small" onClick={onResume}>继续任务</Button>
    : undefined;

  if (run.status === 'interrupted' && !stopping) {
    if (!toolReview && !resume) return null;
    return <div className="mx-auto max-w-3xl w-full px-4 pb-2">
      {toolReview
        ? <Alert type="warning" showIcon title="需要核对工具结果" description={toolReview} action={resume} />
        : resume}
    </div>;
  }

  const message = stopping ? '正在停止任务并保存进度…'
    : run.status === 'stopped' ? '任务已停止，已保存执行进度。' : '任务执行失败，已保存执行进度。';
  return <div className="mx-auto max-w-3xl w-full px-4 pb-2">
    <Alert type={run.status === 'running' ? 'info' : 'warning'} showIcon message={message}
      description={toolReview}
      action={resume}
    />
  </div>;
}
