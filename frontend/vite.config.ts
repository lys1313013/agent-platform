import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import path from 'path';

const apiProxyTarget = process.env.VITE_API_PROXY_TARGET || 'http://localhost:8100';

export default defineConfig({
  plugins: [react()],
  // noVNC performs its browser capability checks with top-level await.
  esbuild: { supported: { 'top-level-await': true } },
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  optimizeDeps: {
    include: ['antd', '@ant-design/icons'],
    exclude: ['@novnc/novnc'],
  },
  server: {
    port: 1717,
    proxy: {
      '/api/cloud-browser': {
        target: apiProxyTarget,
        ws: true,
      },
      // SSE streaming endpoint — needs special handling
      '/api/chat/stream': {
        target: apiProxyTarget,
        changeOrigin: true,
        // Prevent proxy from buffering SSE responses
        configure: (proxy) => {
          proxy.on('proxyRes', (proxyRes) => {
            proxyRes.headers['cache-control'] = 'no-cache';
            proxyRes.headers['x-accel-buffering'] = 'no';
            // Remove any compression that would break streaming
            delete proxyRes.headers['content-encoding'];
            delete proxyRes.headers['content-length'];
          });
        },
      },
      // All other API endpoints
      '/api': {
        target: apiProxyTarget,
        changeOrigin: true,
        ws: true,
      },
    },
  },
});
