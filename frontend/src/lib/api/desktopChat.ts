import { getAuthSignal } from '../authSession';
import { getDesktopBridge } from '../desktop';
import { openJsonEventStream, type EventStreamController, type StreamEvent } from './sse';

export function openDesktopChatStream(
  requestPath: string,
  onEvent: (event: StreamEvent) => void,
  options: RequestInit,
  conversationPath?: string,
): EventStreamController {
  const desktop = getDesktopBridge();
  if (!desktop || !conversationPath) return openJsonEventStream(requestPath, onEvent, options);

  // A route change detaches the UI, while the original subscription can still see completion.
  const view = new AbortController();
  let listener: typeof onEvent | undefined = onEvent;
  view.signal.addEventListener('abort', () => { listener = undefined; }, { once: true });
  const auth = getAuthSignal();
  let runId: string | undefined;
  let sequence = 0;
  let finished = false;
  let retryDelay = 1000;

  const observe = (event: StreamEvent) => {
    if (finished) return;
    if (event.type === 'run' && typeof event.id === 'string') runId = event.id;
    if (typeof event.sequence === 'number') sequence = Math.max(sequence, event.sequence);

    if (event.type === 'done' || (event.type === 'run_status' && event.status === 'completed')) {
      finished = true;
      desktop.notifyChatComplete(conversationPath);
    } else if (event.type === 'access_revoked' || event.type === 'error' || event.type === 'run_status') {
      finished = true;
    } else if (runId && (event.type === 'transport_error' || event.type === 'closed')) {
      const id = runId;
      // Reconnect by run ID without resending the user's message or replaying tool actions in the UI.
      window.setTimeout(() => {
        if (!auth.aborted) openJsonEventStream(`/chat/runs/${encodeURIComponent(id)}/events?after=${sequence}`, observe);
      }, retryDelay);
      retryDelay = Math.min(retryDelay * 2, 30_000);
    }
  };

  const stream = openJsonEventStream(requestPath, (event) => {
    observe(event);
    listener?.(event);
  }, options);
  return Object.assign(view, { accepted: stream.accepted });
}
