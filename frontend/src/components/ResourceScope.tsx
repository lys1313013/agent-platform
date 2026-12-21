import { Form, Segmented, Select } from 'antd';
import { useAuthStore } from '@/stores/authStore';

export function ResourceScope({ editing, tenantOwned = false, legacy = false }: {
  editing: boolean;
  tenantOwned?: boolean;
  legacy?: boolean;
}) {
  const canCreatePublic = useAuthStore(s => s.permissions.includes('resources.manage'));
  const personal = [
    { value: 'private', label: '仅自己可用' },
    { value: 'tenant', label: '共享给租户成员，由我管理' },
  ];
  const managed = { value: 'public', label: '租户公共，由租户管理员管理' };
  return (
    <Form.Item name="visibility" label="可见范围" initialValue="private">
      <Select options={tenantOwned
        ? [...(legacy ? [{ value: 'legacy', label: '仅原有绑定可用' }] : []), managed]
        : [...personal, ...(!editing && canCreatePublic ? [managed] : [])]} />
    </Form.Item>
  );
}

export function ResourceFilter({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  return <Segmented value={value} onChange={onChange} options={[
    { label: '全部', value: 'all' }, { label: '我的资源', value: 'mine' }, { label: '租户共享', value: 'shared' },
  ]} />;
}
