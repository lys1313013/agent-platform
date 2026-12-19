import { useEffect, useRef, useState, type KeyboardEvent, type PointerEvent } from 'react';
import './PanelResizeHandle.css';

interface Props {
  side: 'left' | 'right';
  panelId: string;
  panelName: string;
  label: string;
  widthProperty: `--${string}`;
  className: string;
  hidden?: boolean;
}

/** The pane and its handle are adjacent children of the split layout. */
export default function PanelResizeHandle({ side, panelId, panelName, label, widthProperty, className, hidden }: Props) {
  const handle = useRef<HTMLDivElement>(null);
  const drag = useRef<{ pointerId: number; startX: number; width: number }>();
  const [dragging, setDragging] = useState(false);
  const [percent, setPercent] = useState<number>();
  const panelSibling = side === 'left' ? 'previousElementSibling' : 'nextElementSibling';
  const direction = side === 'left' ? 1 : -1;

  useEffect(() => {
    const layout = handle.current?.parentElement;
    const panel = handle.current?.[panelSibling];
    if (!layout || !panel || hidden) return;
    const measure = () => {
      const width = layout.getBoundingClientRect().width;
      const panelWidth = panel.getBoundingClientRect().width;
      if (width && panelWidth) setPercent(Math.round(100 * panelWidth / width));
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(layout);
    observer.observe(panel);
    return () => observer.disconnect();
  }, [hidden, panelSibling]);

  function setWidth(handle: HTMLDivElement, width: number) {
    const layout = handle.parentElement;
    const totalWidth = layout?.getBoundingClientRect().width;
    if (!totalWidth) return;
    const ratio = Math.max(0, Math.min(100, 100 * width / totalWidth));
    layout.style.setProperty(widthProperty, `${ratio}%`);
  }

  function beginDrag(event: PointerEvent<HTMLDivElement>) {
    const { button, currentTarget, pointerId, clientX } = event;
    const width = currentTarget[panelSibling]?.getBoundingClientRect().width;
    if (button !== 0 || drag.current || !width) return;
    event.preventDefault();
    currentTarget.focus({ preventScroll: true });
    currentTarget.setPointerCapture(pointerId);
    drag.current = { pointerId, startX: clientX, width };
    setDragging(true);
  }

  function move(event: PointerEvent<HTMLDivElement>) {
    const active = drag.current;
    if (active?.pointerId === event.pointerId) {
      setWidth(event.currentTarget, active.width + direction * (event.clientX - active.startX));
    }
  }

  function endDrag(event: PointerEvent<HTMLDivElement>) {
    if (drag.current?.pointerId !== event.pointerId) return;
    drag.current = undefined;
    setDragging(false);
  }

  function keyDown(event: KeyboardEvent<HTMLDivElement>) {
    const { currentTarget, key } = event;
    const width = currentTarget[panelSibling]?.getBoundingClientRect().width;
    if (!width) return;
    const step = event.shiftKey ? 64 : 16;
    const moves: Record<string, number> = {
      ArrowLeft: -step,
      ArrowRight: step,
      Home: -Infinity,
      End: Infinity,
    };
    const offset = moves[key];
    if (typeof offset !== 'number') return;
    event.preventDefault();
    setWidth(currentTarget, width + direction * offset);
  }

  return <div
    ref={handle}
    className={`panel-resize-handle ${className}`}
    hidden={hidden}
    data-dragging={dragging || undefined}
    role="separator"
    aria-label={label}
    aria-orientation="vertical"
    aria-controls={panelId}
    aria-valuenow={percent}
    aria-valuetext={percent === undefined ? undefined : `${panelName}宽度 ${percent}%`}
    tabIndex={0}
    onPointerDown={beginDrag}
    onPointerMove={move}
    onPointerUp={endDrag}
    onPointerCancel={endDrag}
    onLostPointerCapture={endDrag}
    onKeyDown={keyDown}
  />;
}
