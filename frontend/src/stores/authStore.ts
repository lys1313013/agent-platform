import { create } from 'zustand';
import { getAuthGeneration, isCurrentAuthGeneration, onAuthSessionChange } from '@/lib/authSession';
import { tokenStorage, rememberTenant } from '@/lib/auth';
import { authApi, settingsApi } from '@/lib/api';

interface AuthState {
  isAuthenticated: boolean;
  isLoading: boolean;
  error: string | null;
  role: 'user' | 'superadmin' | null;
  tenantRole: 'admin' | 'member' | null;
  permissions: string[];
  username: string | null;
  tenantId: string | null;
  tenantName: string | null;

  login: (usernameOrEmail: string, password: string) => Promise<boolean>;
  register: (username: string, email: string, password: string, tenantName?: string) => Promise<boolean>;
  logout: () => Promise<void>;
  checkAuth: () => boolean;
  clearError: () => void;
  loadProfile: () => Promise<void>;
}

const noPermissions = { role: null, tenantRole: null, permissions: [] };

export const useAuthStore = create<AuthState>((set, get) => ({
  isAuthenticated: tokenStorage.hasTokens(),
  isLoading: false,
  error: null,
  ...noPermissions,
  username: null,
  tenantId: null,
  tenantName: null,

  login: async (usernameOrEmail, password) => {
    tokenStorage.clear();
    const generation = getAuthGeneration();
    set({ isLoading: true, error: null });
    try {
      const tokens = await authApi.login(usernameOrEmail, password);
      if (!isCurrentAuthGeneration(generation)) return false;
      tokenStorage.set(tokens.access_token, tokens.refresh_token);
      set({ isAuthenticated: true, isLoading: false, ...noPermissions });
      await get().loadProfile();
      return isCurrentAuthGeneration(generation);
    } catch (err) {
      if (!isCurrentAuthGeneration(generation)) return false;
      set({
        error: err instanceof Error ? err.message : 'Login failed',
        isLoading: false,
      });
      return false;
    }
  },

  register: async (username, email, password, tenantName) => {
    tokenStorage.clear();
    const generation = getAuthGeneration();
    set({ isLoading: true, error: null });
    try {
      const tokens = await authApi.register(username, email, password, tenantName);
      if (!isCurrentAuthGeneration(generation)) return false;
      tokenStorage.set(tokens.access_token, tokens.refresh_token);
      set({ isAuthenticated: true, isLoading: false, ...noPermissions });
      await get().loadProfile();
      return isCurrentAuthGeneration(generation);
    } catch (err) {
      if (!isCurrentAuthGeneration(generation)) return false;
      set({
        error: err instanceof Error ? err.message : 'Registration failed',
        isLoading: false,
      });
      return false;
    }
  },

  logout: async () => {
    const refresh = tokenStorage.getRefresh();
    // Invalidate immediately; a slow logout response must not clear a later login.
    tokenStorage.clear();
    if (refresh) {
      try {
        await authApi.logout(refresh);
      } catch {
        /* ignore */
      }
    }
  },

  checkAuth: () => {
    const has = tokenStorage.hasTokens();
    if (has !== get().isAuthenticated) {
      set({ isAuthenticated: has, ...noPermissions });
    }
    if (has && !get().username) {
      get().loadProfile();
    }
    return has;
  },

  clearError: () => set({ error: null }),

  loadProfile: async () => {
    const generation = getAuthGeneration();
    set({ error: null });
    try {
      const profile = await settingsApi.getProfile();
      if (!isCurrentAuthGeneration(generation)) return;
      rememberTenant(profile.tenant_id);
      set({
        role: profile.platform_role,
        tenantRole: profile.tenant_role,
        permissions: profile.permissions,
        username: profile.display_name || profile.username,
        tenantId: profile.tenant_id,
        tenantName: profile.tenant_name,
      });
    } catch {
      if (isCurrentAuthGeneration(generation)) set({ error: '加载账号信息失败' });
    }
  },
}));

onAuthSessionChange(() => {
  useAuthStore.setState({ isAuthenticated: false, isLoading: false, error: null, ...noPermissions, username: null, tenantId: null, tenantName: null });
});
