import { readFile, writeFile } from 'node:fs/promises';
import { normalizeBackendOrigin } from '../.desktop/server-origin.mjs';

const pkg = JSON.parse(await readFile(new URL('../package.json', import.meta.url), 'utf8'));
const backendOrigin = normalizeBackendOrigin(process.env.AIO_DESKTOP_SERVER_URL ?? 'http://localhost:1717');
if (!backendOrigin) {
  throw new Error('AIO_DESKTOP_SERVER_URL 应为 HTTPS 服务地址（本机可用 HTTP），不要包含路径或凭证');
}

// Only the compiled entry points and the Vite output belong in the shipped app.
await writeFile(new URL('../.desktop/package.json', import.meta.url), JSON.stringify({
  name: 'aio-agent-platform',
  productName: 'AIO Agent Platform',
  version: pkg.version,
  main: 'main.mjs',
  description: 'AIO Agent Platform 桌面客户端',
  backendOrigin,
}, null, 2));
