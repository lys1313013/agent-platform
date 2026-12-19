import PanelResizeHandle from '@/components/PanelResizeHandle';

interface Props {
  hidden: boolean;
}

export default function CloudBrowserResizeHandle({ hidden }: Props) {
  return <PanelResizeHandle
    side="right"
    panelId="cloud-browser-sidebar"
    panelName="云端浏览器"
    label="调整对话与云端浏览器的宽度"
    widthProperty="--chat-browser-width"
    className="chat-browser-resize-handle"
    hidden={hidden}
  />;
}
