import assert from 'node:assert/strict';
import { cp, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { _electron as electron } from 'playwright';

const webRoot = path.resolve('.desktop/dist');
const assetTypes = { '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.html': 'text/html' };

async function serveWebRequest(req, res) {
  const { pathname } = new URL(req.url, 'http://localhost');
  const file = path.resolve(webRoot, path.extname(pathname) ? '.' + pathname : 'index.html');
  if (!file.startsWith(webRoot + path.sep)) return res.writeHead(404).end();
  const body = await readFile(file).catch(() => null);
  if (!body) return res.writeHead(404).end();
  return res.writeHead(200, { 'Content-Type': assetTypes[path.extname(file)] ?? 'application/octet-stream' }).end(body);
}

test('local settings recover an offline server and an upgrade preserves its address and session', async t => {
  const dir = await mkdtemp(path.join(tmpdir(), 'agent-desktop-server-test-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const defaultOrigin = 'http://localhost:18100';
  let login;
  const server = createServer(async (req, res) => {
    if (!req.url.startsWith('/api/')) return serveWebRequest(req, res);
    res.setHeader('Content-Type', 'application/json');
    if (req.method === 'POST' && req.url === '/api/auth/login') {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      login = { origin: req.headers.origin, body: JSON.parse(Buffer.concat(chunks)) };
      return res.writeHead(401).end(JSON.stringify({ detail: '新服务器拒绝了测试登录' }));
    }
    res.writeHead(404).end();
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => server.close(resolve)));
  const selectedOrigin = `http://127.0.0.1:${server.address().port}`;

  const bundle = path.join(dir, 'app');
  await cp('.desktop', bundle, { recursive: true });
  const manifestPath = path.join(bundle, 'package.json');
  const manifest = JSON.parse(await readFile(manifestPath, 'utf8'));
  assert.equal(manifest.productName, 'Agent Platform');
  assert.equal(manifest.name, 'agent-platform');
  assert.equal(manifest.description, 'Agent Platform 桌面客户端');
  await writeFile(manifestPath, JSON.stringify({ ...manifest, backendOrigin: defaultOrigin }));
  const profile = path.join(dir, 'AIO Agent Platform');
  const launch = dataDir => electron.launch({ args: [bundle, '--user-data-dir=' + dataDir] });
  const saveAddress = page => page.getByRole('button', { name: '保存并连接' }).click();
  const serverAddress = page => page.getByRole('textbox', { name: '服务器地址' });
  const storageKey = 'desktop-server-test';

  const app = await launch(profile);
  try {
    assert.equal(await app.evaluate(({ app }) => app.getName()), 'Agent Platform');
    const page = await t.waitFor(() => {
      const localSettings = app.windows().find(window => window.url().startsWith('agent-platform://desktop/'));
      assert.ok(localSettings);
      return localSettings;
    });
    await page.getByText('暂时无法打开服务器网页。请检查服务地址和网络后重试。').waitFor();
    await page.evaluate(key => localStorage.setItem(key, 'default-server'), storageKey);
    assert.equal(await page.evaluate(() => typeof globalThis.agentDesktop), 'undefined');
    assert.equal(await page.evaluate(() => typeof globalThis.aioDesktop), 'undefined');
    assert.equal(await serverAddress(page).inputValue(), defaultOrigin);
    await serverAddress(page).fill(selectedOrigin + '/api');
    await saveAddress(page);
    await page.getByText('请填写协议、主机和可选端口。远程服务使用 HTTPS，本机可用 HTTP。').waitFor();

    await serverAddress(page).fill(selectedOrigin + '/');
    const switchedWindow = app.waitForEvent('window');
    await saveAddress(page).catch(error => { if (!page.isClosed()) throw error; });
    const switchedPage = await switchedWindow;
    await switchedPage.getByPlaceholder('alice').waitFor();
    assert.equal(switchedPage.url(), selectedOrigin + '/login');
    assert.equal(await switchedPage.evaluate(() => typeof globalThis.agentDesktopSettings), 'undefined');
    assert.equal(await switchedPage.evaluate(() => typeof globalThis.agentDesktop?.notifyChatComplete), 'function');
    assert.equal(await switchedPage.evaluate(() => typeof globalThis.aioDesktop?.notifyChatComplete), 'function');
    assert.equal(page.isClosed(), true);
    assert.equal(await switchedPage.evaluate(key => localStorage.getItem(key), storageKey), null);

    await switchedPage.getByPlaceholder('alice').fill('desktop-test');
    await switchedPage.locator('input[type=password]').fill('fixture-password');
    await switchedPage.locator('button[type=submit]').click();
    await switchedPage.getByText('新服务器拒绝了测试登录').waitFor();
    assert.deepEqual(login, {
      origin: selectedOrigin, body: { username_or_email: 'desktop-test', password: 'fixture-password' },
    });
    await switchedPage.evaluate(key => localStorage.setItem(key, 'selected-server'), storageKey);
  } finally {
    await app.close();
  }

  // Simulate the renamed app's first launch without touching the host's profiles.
  await writeFile(path.join(bundle, 'upgrade.mjs'), `
    import { app } from 'electron';
    import path from 'node:path';
    app.setPath('appData', path.dirname(app.getAppPath()));
    app.commandLine.removeSwitch('user-data-dir');
    await import('./main.mjs');
  `);
  await writeFile(manifestPath, JSON.stringify({ ...manifest, main: 'upgrade.mjs', backendOrigin: defaultOrigin }));
  const restartedApp = await launch(path.join(dir, manifest.productName));
  try {
    for (const key of ['userData', 'sessionData']) {
      const location = await restartedApp.evaluate(({ app }, key) => app.getPath(key), key);
      assert.equal(path.basename(location), path.basename(profile));
    }
    const page = await restartedApp.firstWindow();
    await page.getByPlaceholder('alice').waitFor();
    assert.equal(page.url(), selectedOrigin + '/login');
    assert.equal(await page.evaluate(key => localStorage.getItem(key), storageKey), 'selected-server');
    const menuWindow = restartedApp.waitForEvent('window');
    await restartedApp.evaluate(({ Menu }) => Menu.getApplicationMenu().getMenuItemById('server-settings').click());
    const settingsPage = await menuWindow;
    await serverAddress(settingsPage).waitFor();
    assert.equal(await serverAddress(settingsPage).inputValue(), selectedOrigin);
    assert.equal(await settingsPage.evaluate(key => localStorage.getItem(key), storageKey), null);
  } finally {
    await restartedApp.close();
  }
});

test('the installed shell supports same-origin login, navigation, and chat completion notifications', async t => {
  const dir = await mkdtemp(path.join(tmpdir(), 'agent-desktop-test-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const server = createServer();
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => server.close(resolve)));
  const backendOrigin = `http://127.0.0.1:${server.address().port}`;
  const claims = { sub: 'desktop-user', role: 'user', exp: Math.floor(Date.now() / 1000) + 600 };
  const token = 'fixture.' + Buffer.from(JSON.stringify(claims)).toString('base64url') + '.fixture';
  const agent = { id: 'fixture', name: '桌面测试智能体' };
  const alternateAgent = { id: 'alternate', name: '写作智能体', icon: 'pen' };
  const chatSession = { id: 'chat-fixture', agent_id: agent.id, title: '桌面对话' };
  const messages = [];
  const chatUrl = `${backendOrigin}/portal/agents/${agent.id}/chat/${chatSession.id}`;
  let run = null;
  let completeTurn;
  let login;
  let portalHeaders;
  server.on('request', async (req, res) => {
    if (!req.url.startsWith('/api/')) return serveWebRequest(req, res);
    res.setHeader('Content-Type', 'application/json');
    if (req.method === 'POST' && req.url === '/api/auth/login') {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      login = { origin: req.headers.origin, body: JSON.parse(Buffer.concat(chunks)) };
      return res.end(JSON.stringify({ access_token: token, refresh_token: 'fixture-refresh' }));
    }
    if (req.url === '/api/settings/profile') {
      return res.end(JSON.stringify({
        username: 'desktop-test', tenant_id: 'desktop-tenant', tenant_name: 'Test',
        platform_role: 'user', tenant_role: 'member', permissions: ['resources.own', 'resources.use', 'usage.personal'],
      }));
    }
    if (req.url === '/api/portal/agents') {
      portalHeaders = req.headers;
      return res.end(JSON.stringify([agent, alternateAgent]));
    }
    if (req.url === `/api/portal/agents/${agent.id}`) return res.end(JSON.stringify(agent));
    if (req.url === `/api/portal/agents/${alternateAgent.id}`) return res.end(JSON.stringify(alternateAgent));
    if (req.url.startsWith('/api/sessions?')) {
      const listedAgent = new URL(req.url, backendOrigin).searchParams.get('agent_id');
      return res.end(JSON.stringify(listedAgent === agent.id ? [chatSession] : []));
    }
    if (req.url.startsWith(`/api/sessions/${chatSession.id}?`)) {
      return res.end(JSON.stringify({ ...chatSession, messages, has_more_messages: false }));
    }
    if (req.url === `/api/chat/sessions/${chatSession.id}/run`) return res.end(JSON.stringify(run));
    if (req.method === 'POST' && req.url === '/api/chat/stream') {
      req.resume();
      const id = `run-${messages.length + 1}`;
      run = { id, session_id: chatSession.id, assistant_message_id: id, status: 'running', can_resume: false };
      res.setHeader('Content-Type', 'text/event-stream');
      const frame = event => `data: ${JSON.stringify(event)}\n\n`;
      res.write(frame({ type: 'run', ...run }));
      completeTurn = (content) => {
        messages.push({ id, role: 'assistant', content, created_at: new Date().toISOString() });
        run = { ...run, status: 'completed' };
        res.end(frame({ type: 'done', content, message_id: id, sequence: 1 }) + frame({ type: 'run_status', ...run }));
      };
      return;
    }
    res.writeHead(404).end();
  });

  const bundle = path.join(dir, 'app');
  await cp('.desktop', bundle, { recursive: true });
  const manifestPath = path.join(bundle, 'package.json');
  const manifest = JSON.parse(await readFile(manifestPath, 'utf8'));
  await writeFile(manifestPath, JSON.stringify({ ...manifest, backendOrigin }));
  const app = await electron.launch({ args: [bundle, '--user-data-dir=' + path.join(dir, 'profile')] });
  try {
    const page = await app.firstWindow();
    await page.getByPlaceholder('alice').waitFor();
    assert.equal(page.url(), backendOrigin + '/login');
    assert.equal(await page.evaluate(() => typeof globalThis.require), 'undefined');
    await page.getByRole('link', { name: '立即注册' }).click();
    await page.reload();
    await page.getByPlaceholder('alice@example.com').waitFor();
    assert.equal(page.url(), backendOrigin + '/register');
    await page.goto(backendOrigin + '/login');
    await page.getByPlaceholder('alice').fill('desktop-test');
    await page.locator('input[type=password]').fill('fixture-password');
    await page.locator('button[type=submit]').click();
    await page.getByText('桌面测试智能体').waitFor();
    assert.equal(page.url(), backendOrigin + '/portal');
    assert.equal(portalHeaders.authorization, 'Bearer ' + token);
    assert.equal(portalHeaders['x-expected-user-id'], 'desktop-user');
    assert.equal(portalHeaders['x-expected-tenant-id'], 'desktop-tenant');
    assert.deepEqual(login, {
      origin: backendOrigin, body: { username_or_email: 'desktop-test', password: 'fixture-password' },
    });
    assert.equal(await page.getByRole('button', { name: '添加智能体' }).count(), 0);
    await page.getByRole('button', { name: /桌面测试智能体/ }).click();
    await page.waitForURL(`${backendOrigin}/portal/agents/${agent.id}/chat`);
    await page.getByPlaceholder('输入你的问题，或分享一个想法…').waitFor();

    // Exercise the real renderer and main process, independent of the host OS notification settings.
    await app.evaluate(({ ipcMain, Notification }) => {
      globalThis.chatNotifications = [];
      globalThis.chatCompletions = 0;
      Notification.isSupported = () => true;
      Notification.prototype.show = function () { globalThis.chatNotifications.push(this); };
      ipcMain.on('chat:completed', () => { globalThis.chatCompletions += 1; });
    });
    const countNotifications = () => app.evaluate(() => globalThis.chatNotifications.length);
    const clickNotification = () => app.evaluate(() => globalThis.chatNotifications.at(-1).emit('click'));
    const window = await app.browserWindow(page);
    await page.goto(chatUrl);

    async function focusChat() {
      await app.evaluate(({ app }) => app.focus());
      await window.evaluate(window => window.focus());
      await t.waitFor(async () => assert.equal(await window.evaluate(window => window.isFocused()), true));
    }

    const composer = page.getByPlaceholder('输入你的问题，或分享一个想法…');
    const switcher = (item) => page.getByRole('button', { name: `切换智能体：${item.name}` });
    await composer.fill('留在原对话的草稿');
    await switcher(agent).click();
    await page.getByRole('menuitem', { name: alternateAgent.name }).click();
    await page.waitForURL(`${backendOrigin}/portal/agents/${alternateAgent.id}/chat`);
    await page.getByText(`欢迎使用 ${alternateAgent.name}`, { exact: true }).waitFor();
    assert.equal(await composer.inputValue(), '');
    assert.equal(await page.getByText(chatSession.title, { exact: true }).count(), 0);

    const originalViewport = await page.evaluate(() => ({ width: globalThis.innerWidth, height: globalThis.innerHeight }));
    await page.setViewportSize({ width: 390, height: 844 });
    await page.getByRole('button', { name: '打开导航与对话历史' }).waitFor();
    await switcher(alternateAgent).press('Enter');
    await page.getByRole('menuitem', { name: agent.name }).click();
    await page.waitForURL(`${backendOrigin}/portal/agents/${agent.id}/chat`);
    await switcher(agent).waitFor();
    await page.setViewportSize(originalViewport);
    await page.goBack();
    await page.goBack();
    await page.waitForURL(chatUrl);
    await switcher(agent).waitFor();
    assert.equal(await composer.inputValue(), '留在原对话的草稿');

    async function send(message) {
      completeTurn = undefined;
      await page.getByPlaceholder('输入你的问题，或分享一个想法…').fill(message);
      await page.getByRole('button', { name: '发送消息' }).click();
      await page.getByRole('button', { name: '停止生成' }).waitFor();
      await t.waitFor(() => assert.equal(typeof completeTurn, 'function'));
    }

    await send('留在原对话');
    await focusChat();
    completeTurn('当前对话中的回复');
    await page.getByText('当前对话中的回复', { exact: true }).waitFor();
    assert.equal(await page.getByText('智能体已回复', { exact: true }).count(), 0);
    assert.equal(await countNotifications(), 0);

    await send('切换到其他页面');
    await page.getByRole('button', { name: '智能体平台' }).click();
    await page.waitForURL(backendOrigin + '/portal');
    await focusChat();
    completeTurn('离开对话后的回复');
    await t.waitFor(async () => assert.equal(await app.evaluate(() => globalThis.chatCompletions), 2));
    assert.equal(await page.getByRole('button', { name: '查看对话' }).count(), 0);
    assert.equal(await countNotifications(), 0);
    await page.goBack();
    await page.waitForURL(chatUrl);
    await page.getByText('离开对话后的回复', { exact: true }).waitFor();

    await send('切换到其他窗口');
    await page.getByRole('button', { name: '智能体平台' }).click();
    await page.waitForURL(backendOrigin + '/portal');
    await app.evaluate(({ BrowserWindow }) => {
      globalThis.otherWindow = new BrowserWindow({ width: 400, height: 300 });
      globalThis.otherWindow.focus();
    });
    await t.waitFor(async () => assert.equal(await window.evaluate(window => window.isFocused()), false));
    completeTurn('另一个窗口前台时的回复');
    await t.waitFor(async () => assert.equal(await countNotifications(), 1), { timeout: 5000 });
    assert.equal(await app.evaluate(() => globalThis.chatNotifications[0].title), 'Agent Platform');
    await clickNotification();
    await page.waitForURL(chatUrl);
    await page.getByText('另一个窗口前台时的回复', { exact: true }).waitFor();
    await app.evaluate(() => globalThis.otherWindow.close());

    await send('最小化窗口');
    await window.evaluate(window => window.minimize());
    await t.waitFor(async () => assert.equal(await window.evaluate(window => window.isMinimized()), true));
    completeTurn('最小化后的回复');
    await t.waitFor(async () => assert.equal(await countNotifications(), 2), { timeout: 5000 });
    await clickNotification();
    await t.waitFor(async () => assert.equal(await window.evaluate(window => window.isMinimized()), false));
    await page.getByText('最小化后的回复', { exact: true }).waitFor();

    await send('系统横幅不可用');
    await window.evaluate(window => window.minimize());
    await t.waitFor(async () => assert.equal(await window.evaluate(window => window.isMinimized()), true));
    completeTurn('横幅不可用时的回复');
    await t.waitFor(async () => assert.equal(await countNotifications(), 3), { timeout: 5000 });
    await app.evaluate(() => globalThis.chatNotifications.at(-1).emit('failed'));
    await window.evaluate(window => { window.restore(); window.focus(); });
    await page.getByText('横幅不可用时的回复', { exact: true }).waitFor();

    const viewChat = page.getByRole('button', { name: '查看对话' });
    await send('切换对话后系统通知不可用');
    assert.equal(await viewChat.count(), 0);
    await switcher(agent).click();
    await page.getByRole('menuitem', { name: alternateAgent.name }).click();
    await page.waitForURL(`${backendOrigin}/portal/agents/${alternateAgent.id}/chat`);
    await window.evaluate(window => window.minimize());
    await t.waitFor(async () => assert.equal(await window.evaluate(window => window.isMinimized()), true));
    await app.evaluate(({ Notification }) => { Notification.isSupported = () => false; });
    completeTurn('切换对话后的回复');
    await viewChat.waitFor({ state: 'attached' });
    await window.evaluate(window => { window.restore(); window.focus(); });
    await viewChat.waitFor();
    await page.goBack();
    await page.waitForURL(chatUrl);
    await page.getByText('切换对话后的回复', { exact: true }).waitFor();
    await viewChat.waitFor({ state: 'detached' });
  } finally {
    await app.close();
  }
});
