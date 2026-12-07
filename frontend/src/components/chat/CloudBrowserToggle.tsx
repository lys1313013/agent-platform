import { Button, Tooltip } from 'antd';
import { PanelRight } from 'lucide-react';

interface Props {
  open: boolean;
  onToggle: () => void;
  className?: string;
}

export default function CloudBrowserToggle({ open, onToggle, className }: Props) {
  const label = open ? '收起云端浏览器' : '打开云端浏览器';

  return <Tooltip title={label}>
    <Button
      type="text"
      className={className}
      icon={<PanelRight aria-hidden="true" size={19} strokeWidth={1.65} />}
      aria-label={label}
      aria-expanded={open}
      aria-controls="cloud-browser-sidebar"
      onClick={onToggle}
    />
  </Tooltip>;
}
