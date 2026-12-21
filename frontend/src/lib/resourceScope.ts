export function resourceScope(value: string, editing: boolean) {
  const managed = value === 'public';
  return {
    visibility: (managed ? 'tenant' : value) as 'tenant' | 'private',
    ...(!editing && { tenant_owned: managed }),
  };
}

export function matchesScope(resource: { can_edit?: boolean; tenant_owned?: boolean; visibility?: string }, filter: string) {
  if (filter === 'mine') return resource.can_edit && !resource.tenant_owned;
  if (filter === 'shared') return resource.visibility === 'tenant';
  return true;
}
