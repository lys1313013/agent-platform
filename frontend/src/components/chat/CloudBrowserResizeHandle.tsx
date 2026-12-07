import { useEffect, useRef, useState, type KeyboardEvent, type PointerEvent } from 'react';

interface Props {
  hidden: boolean;
}

export default function CloudBrowserResizeHandle({ hidden }: Props) {
  const handle = useRef<HTMLDivElement>(null);
  const drag = useRef<{ pointerId: number; startX: number; width: number }>();
  const [dragging, setDragging] = useState(false);
  const [percent, setPercent] = useState(49);

  useEffect(() => {
    const layout = handle.current?.parentElement;
    const panel = handle.current?.nextElementSibling;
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
  }, [hidden]);

  function setWidth(handle: HTMLDivElement, width: number) {
    const layout = handle.parentElement;
    const totalWidth = layout?.getBoundingClientRect().width;
    if (!totalWidth) return;
    const ratio = Math.max(0, Math.min(100, 100 * width / totalWidth));
    layout.style.setProperty('--chat-browser-width', `${ratio}%`);
  }

  function beginDrag(event: PointerEvent<HTMLDivElement>) {
    const { button, currentTarget, pointerId, clientX } = event;
    const width = currentTarget.nextElementSibling?.getBoundingClientRect().width;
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
      setWidth(event.currentTarget, active.width + active.startX - event.clientX);
    }
  }

  function endDrag(event: PointerEvent<HTMLDivElement>) {
    if (drag.current?.pointerId !== event.pointerId) return;
    drag.current = undefined;
    setDragging(false);
  }

  function keyDown(event: KeyboardEvent<HTMLDivElement>) {
    const { currentTarget, key } = event;
    const width = currentTarget.nextElementSibling?.getBoundingClientRect().width;
    if (!width) return;
    const step = event.shiftKey ? 64 : 16;
    const sizes: Record<string, number> = {
      ArrowLeft: width + step,
      ArrowRight: width - step,
      Home: Infinity,
      End: 0,
    };
    const next = sizes[key];
    if (typeof next !== 'number') return;
    event.preventDefault();
    setWidth(currentTarget, next);
  }

  return <div
    ref={handle}
    className="chat-browser-resize-handle"
    hidden={hidden}
    data-dragging={dragging || undefined}
    role="separator"
    aria-label="调整对话与云端浏览器的宽度"
    aria-orientation="vertical"
    aria-controls="cloud-browser-sidebar"
    aria-valuenow={percent}
    aria-valuetext={`云端浏览器宽度 ${percent}%`}
    tabIndex={0}
    onPointerDown={beginDrag}
    onPointerMove={move}
    onPointerUp={endDrag}
    onPointerCancel={endDrag}
    onLostPointerCapture={endDrag}
    onKeyDown={keyDown}
  />;
}
