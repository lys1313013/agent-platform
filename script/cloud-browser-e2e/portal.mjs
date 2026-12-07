import { execFileSync, spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from '../../frontend/node_modules/playwright/index.mjs';

const env = process.env;
const tlsSpki = env.CLOUD_BROWSER_E2E_TLS_SPKI;
const options = new Map();
for (let index = 2; index < process.argv.length; index += 2) {
  options.set(process.argv[index], process.argv[index + 1]);
}
const portal = new URL(options.get('--portal') ?? 'http://127.0.0.1:18117');
const fixture = new URL(options.get('--fixture') ?? 'http://127.0.0.1:18178');
const agentId = options.get('--agent-id');
const artifacts = resolve(options.get('--artifacts') ?? '');
const required = [
  'CLOUD_BROWSER_PLATFORM_USER', 'CLOUD_BROWSER_PLATFORM_PASSWORD',
  'CLOUD_BROWSER_FIXTURE_USER', 'CLOUD_BROWSER_FIXTURE_PASSWORD',
];
const secrets = required.map((key) => env[key]);
const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
if (!agentId || !uuid.test(agentId) || !options.get('--artifacts') || secrets.some((value) => !value)) {
  console.error('Provide --agent-id UUID, --artifacts DIRECTORY, and the four platform/fixture credential variables.');
  process.exit(2);
}
const loopback = ['localhost', '127.0.0.1', '[::1]'];
if (!['http:', 'https:'].includes(portal.protocol) || fixture.protocol !== 'http:'
  || [portal, fixture].some((url) => !loopback.includes(url.hostname) || url.username || url.password)) {
  console.error('Use a loopback HTTP(S) portal and a loopback HTTP fixture.');
  process.exit(2);
}
if (tlsSpki !== undefined && (portal.protocol !== 'https:' || !/^[A-Za-z0-9+/]{43}=$/.test(tlsSpki)
  || Buffer.from(tlsSpki, 'base64').toString('base64') !== tlsSpki)) {
  console.error('CLOUD_BROWSER_E2E_TLS_SPKI requires an HTTPS portal and one base64 SHA-256 SPKI fingerprint.');
  process.exit(2);
}
if (env.CLOUD_BROWSER_E2E_DISPOSABLE_STACK !== '1') {
  console.error('Set CLOUD_BROWSER_E2E_DISPOSABLE_STACK=1 for the disposable stack.');
  process.exit(2);
}

function safeMessage(error) {
  let message = error instanceof Error ? error.message : String(error);
  for (const secret of secrets) message = message.replaceAll(secret, '[redacted]');
  return message;
}

async function checkpoint(page, command, sessionId, handoff) {
  const argv = [
    fileURLToPath(new URL('acceptance.py', import.meta.url)), command, '--session-id', sessionId,
    '--backend', options.get('--backend') ?? 'http://127.0.0.1:18100',
    '--fixture', fixture.origin, '--gated',
  ];
  if (handoff) argv.push('--source-run-id', handoff.run, '--browser-id', handoff.browser_id);
  const deadline = Date.now() + 12_000;
  do {
    const result = spawnSync('python3', argv, { encoding: 'utf8' });
    if (result.status === 0) {
      console.log(result.stdout.trim());
      return JSON.parse(result.stdout);
    }
    if (result.error || Date.now() >= deadline) {
      throw new Error(result.error?.message ?? (result.stdout + result.stderr).trim());
    }
    await page.waitForTimeout(400);
  } while (true);
}

async function releaseViewerCheckpoint(name) {
  const deadline = Date.now() + 4_000;
  do {
    const response = await fetch(new URL(`/viewer-checkpoints/${name}`, fixture), {
      method: 'POST', signal: AbortSignal.timeout(1_500),
    });
    if (response.ok) return;
    if (response.status !== 409) throw new Error(`Viewer checkpoint ${name} failed: ${response.status}`);
    await new Promise((done) => setTimeout(done, 120));
  } while (Date.now() < deadline);
  throw new Error(`The fixture did not reach viewer checkpoint ${name}`);
}

function recognizedWords(frame) {
  const tsv = execFileSync('tesseract', ['stdin', 'stdout', '--psm', '11', 'tsv'], {
    input: frame, encoding: 'utf8', stdio: ['pipe', 'pipe', 'ignore'],
  });
  return tsv.trim().split('\n').slice(1).flatMap((row) => {
    const columns = row.split('\t');
    if (columns[0] !== '5' || !columns[11]) return [];
    const [x, y, width, height] = columns.slice(6, 10).map(Number);
    return [{ text: columns[11].toLowerCase(), x: x + width / 2, y: y + height / 2 }];
  });
}

async function waitForFrame(page, canvas, words, filename) {
  const deadline = Date.now() + 25_000;
  while (Date.now() < deadline) {
    if (await canvas.isVisible()) {
      const frame = await canvas.evaluate((element) => ({
        png: element.toDataURL('image/png').split(',')[1],
        width: element.width,
        height: element.height,
      }));
      if (frame.png && frame.width > 0 && frame.height > 0) {
        const bytes = Buffer.from(frame.png, 'base64');
        const recognized = recognizedWords(bytes);
        const text = recognized.map((word) => word.text).join(' ');
        if (text.includes(words)) {
          writeFileSync(resolve(artifacts, filename), bytes, { mode: 0o600 });
          console.log(`Observed noVNC frame: ${words}`);
          return { ...frame, recognized };
        }
      }
    }
    await page.waitForTimeout(250);
  }
  throw new Error(`noVNC frame did not show "${words}"`);
}

async function clickCanvasWord(page, canvas, frame, label) {
  const word = frame.recognized.find((word) => word.text === label);
  const bounds = await canvas.boundingBox();
  if (!word || !bounds) throw new Error(`Could not locate "${label}" in the viewer frame`);
  await page.mouse.click(
    bounds.x + word.x * bounds.width / frame.width,
    bounds.y + word.y * bounds.height / frame.height,
  );
}

async function verifyChatScrollIsolation(panel) {
  const result = await panel.evaluate((aside) => {
    const workspace = aside.closest('.chat-window-with-browser');
    const shell = workspace.parentElement;
    const messages = workspace.querySelector('.chat-message-scroll');
    const history = messages.querySelector('.chat-message-list');
    const composer = workspace.querySelector('.chat-composer textarea');
    const toolbar = aside.querySelector('.cloud-browser-toolbar');
    const top = toolbar.getBoundingClientRect().top;
    const originalScroll = messages.scrollTop;

    // Model a successful tool result below the fold in a long conversation.
    const turn = document.createElement('div');
    turn.innerHTML = '<div class="tool-call-card" data-status="success">'
      + '<button class="tool-call-trigger"><span>Tool result</span>'
      + '<span class="tool-call-status-label">完成</span></button></div>';
    turn.style.paddingTop = `${shell.clientHeight * 2}px`;
    history.append(turn);
    try {
      messages.scrollTop = messages.scrollHeight;
      if (messages.scrollTop === 0) return 'Message history did not scroll';
      const status = turn.querySelector('.tool-call-status-label');
      if (!messages.contains(status.offsetParent)) return 'Tool status escaped the message scroll area';
      if (shell.scrollHeight > shell.clientHeight + 1) return 'Chat shell overflowed vertically';
      shell.scrollTop = 100;
      status.scrollIntoView({ block: 'center' });
      composer.focus();
      if (shell.scrollTop !== 0 || Math.abs(toolbar.getBoundingClientRect().top - top) > 1) {
        return 'Scrolling chat moved the browser toolbar';
      }
      const input = composer.getBoundingClientRect();
      const bounds = shell.getBoundingClientRect();
      if (input.top < bounds.top - 1 || input.bottom > bounds.bottom + 1) {
        return 'The chat composer moved outside the chat shell';
      }
      return null;
    } finally {
      turn.remove();
      messages.scrollTop = originalScroll;
      composer.blur();
    }
  });
  if (result) throw new Error(result);
}

async function typeCanvasText(keyboard, value) {
  if (!value || /[^ -~]/.test(value)) throw new Error('Synthetic browser input must use printable US ASCII');
  const shifted = '~!@#$%^&*()_+{}|:"<>?';
  const physicalKeys = [
    'Backquote', 'Digit1', 'Digit2', 'Digit3', 'Digit4', 'Digit5',
    'Digit6', 'Digit7', 'Digit8', 'Digit9', 'Digit0', 'Minus', 'Equal',
    'BracketLeft', 'BracketRight', 'Backslash', 'Semicolon', 'Quote', 'Comma', 'Period', 'Slash',
  ];
  const options = { delay: 25 };

  // noVNC sends physical scan codes. The remote keyboard needs the Shift events.
  for (const char of value) {
    const index = shifted.indexOf(char);
    if (index !== -1) {
      await keyboard.press(`Shift+${physicalKeys[index]}`, options);
    } else if (/^[A-Z]$/.test(char)) {
      await keyboard.press(`Shift+Key${char}`, options);
    } else {
      await keyboard.type(char, options);
    }
  }
}

async function main() {
  mkdirSync(artifacts, { recursive: true, mode: 0o700 });
  execFileSync('tesseract', ['--version'], { stdio: 'ignore' });
  const browser = await chromium.launch({
    headless: env.CLOUD_BROWSER_E2E_HEADED !== '1',
    ...(existsSync(chromium.executablePath()) ? {} : { channel: 'chrome' }),
    ...(tlsSpki ? { args: [`--ignore-certificate-errors-spki-list=${tlsSpki}`] } : {}),
  });
  try {
    const page = await browser.newPage({ viewport: { width: 1720, height: 1080 } });
    page.setDefaultTimeout(20_000);
    await page.goto(new URL('/login', portal).href);
    await page.getByLabel('用户名或邮箱', { exact: true }).fill(env.CLOUD_BROWSER_PLATFORM_USER);
    await page.getByLabel('密码', { exact: true }).fill(env.CLOUD_BROWSER_PLATFORM_PASSWORD);
    await page.locator('form button[type=submit]').click();
    await page.waitForURL((url) => ['/agents', '/portal'].includes(url.pathname));
    console.log('Platform login completed');
    await page.goto(new URL(`/portal/agents/${agentId}/chat`, portal).href);

    const header = page.locator('.portal-chat-header');
    const openButton = header.getByRole('button', { name: '打开云端浏览器', exact: true });
    const collapseButton = header.getByRole('button', { name: '收起云端浏览器', exact: true });
    const panel = page.locator('#cloud-browser-sidebar');
    const canvas = panel.getByTestId('cloud-browser-screen').locator('canvas');
    const manual = panel.getByText('手动浏览', { exact: true });
    const controlling = panel.getByText('人工控制', { exact: true });
    const readonly = panel.getByText('Agent 正在操作 · 只读', { exact: true });
    const composer = page.locator('.chat-composer');
    const viewerSockets = new Set();
    page.on('websocket', (socket) => {
      if (!new URL(socket.url()).pathname.startsWith('/api/cloud-browser/streams/')) return;
      viewerSockets.add(socket);
      socket.on('close', () => viewerSockets.delete(socket));
    });

    await openButton.waitFor();
    await panel.waitFor({ state: 'hidden' });
    if (await composer.getByRole('checkbox', { name: '云端浏览器', exact: true }).count()
      || await composer.getByRole('button', { name: /云端浏览器|浏览器身份/ }).count()
      || await composer.getByText(/临时身份|新建身份/).count()) {
      throw new Error('The old cloud-browser controls are still present in the chat composer');
    }
    const response = await fetch(new URL('/health', fixture), { signal: AbortSignal.timeout(2_000) });
    if (!response.ok) throw new Error('The synthetic site fixture is unavailable');
    const site = new URL((await response.json()).target_origin);
    if (site.protocol !== 'http:' || !site.hostname.endsWith('.cloud-browser.test') || site.username || site.password) {
      throw new Error('The fixture must use an isolated HTTP site under .cloud-browser.test');
    }
    const sessionIdFromUrl = (url) => uuid.test(url.pathname.split('/').at(-1));
    const chatId = () => new URL(page.url()).pathname.split('/').at(-1);
    const showPanel = async () => {
      await header.getByRole('button', { name: /^(打开|收起)云端浏览器$/ }).waitFor();
      if (await openButton.isVisible()) await openButton.click();
    };
    const navigateCanvas = async (path) => {
      // The noVNC screen contains the Chromium window chrome. Click the address
      // bar directly because the local Chromium can intercept Control+L.
      await panel.getByText('正在连接画面', { exact: true }).waitFor({ state: 'hidden' });
      await canvas.waitFor({ state: 'visible' });
      const bounds = await canvas.boundingBox();
      const height = await canvas.evaluate((element) => element.height);
      if (!bounds || !height) throw new Error('Manual Chromium screen is unavailable');
      await page.mouse.click(bounds.x + bounds.width / 2, bounds.y + 61 * bounds.height / height);
      await page.keyboard.press('Control+a');
      await typeCanvasText(page.keyboard, new URL(path, site).href);
      await page.keyboard.press('Enter');
    };

    await openButton.click();
    await page.waitForURL(sessionIdFromUrl);
    const sessionId = chatId();
    console.log(`Chat session: ${sessionId}`);
    await manual.waitFor({ timeout: 145_000 });
    await navigateCanvas('/manual-checkpoint');
    await waitForFrame(page, canvas, 'synthetic manual browser ready', '00-manual-before-chat.png');
    const initial = await checkpoint(page, 'checkpoint-manual', sessionId);
    if (await page.getByRole('checkbox', { name: '允许访问公开网站', exact: true }).count()
      || await page.getByRole('textbox', { name: '允许访问的网站来源', exact: true }).count()) {
      throw new Error('Cloud browser chat still exposes the old website scope controls');
    }
    await page.getByRole('textbox', { name: '对话消息' }).fill(
      'CLOUD_BROWSER_E2E_GATED 打开测试登录页，等待我接管并登录，交还后记录一次操作',
    );
    await page.getByRole('button', { name: '发送消息', exact: true }).click();
    await readonly.waitFor({ timeout: 145_000 });
    await waitForFrame(page, canvas, 'synthetic sign in', '01-login-readonly.png');
    await page.screenshot({ path: resolve(artifacts, '01-portal-readonly.png') });
    await releaseViewerCheckpoint('login-frame');
    await panel.getByText('等待人工接管', { exact: true }).waitFor();
    const handoff = await checkpoint(page, 'checkpoint', sessionId);
    if (initial.browser_id !== handoff.browser_id) throw new Error('The agent did not reuse the manually opened browser');
    const waitForSameHandoff = async ({ disconnected = false } = {}) => {
      await panel.getByText('等待人工接管', { exact: true }).waitFor();
      const restored = await checkpoint(page, 'checkpoint', sessionId);
      if (restored.browser_id !== handoff.browser_id || restored.handoff_id !== handoff.handoff_id
        || restored.run !== handoff.run || (disconnected && restored.control_epoch <= handoff.control_epoch)) {
        throw new Error('The same browser, handoff and run did not survive reconnection');
      }
    };
    if (env.CLOUD_BROWSER_E2E_RECONNECT === '1') {
      await page.reload();
      await waitForSameHandoff();
      await panel.getByRole('button', { name: '控制浏览器', exact: true }).click();
      await panel.getByText('人工控制', { exact: true }).waitFor();
      await waitForFrame(page, canvas, 'synthetic sign in', '01-before-disconnect.png');
      await page.reload();
      await waitForSameHandoff({ disconnected: true });
    }

    await panel.getByRole('button', { name: '控制浏览器', exact: true }).click();
    await panel.getByText('人工控制', { exact: true }).waitFor();
    const login = await waitForFrame(page, canvas, 'synthetic sign in', '01-login-control.png');
    const active = await checkpoint(page, 'checkpoint-control', sessionId);
    const originalCanvas = await canvas.elementHandle();
    const sockets = [...viewerSockets];
    if (!sockets.length) throw new Error('Manual browser control has no open noVNC WebSocket');
    await collapseButton.click();
    await panel.waitFor({ state: 'hidden' });
    await openButton.click();
    await controlling.waitFor();
    const expanded = await checkpoint(page, 'checkpoint-control', sessionId);
    for (const key of ['browser_id', 'run', 'handoff_id', 'control_epoch']) {
      if (active[key] !== expanded[key]) throw new Error(`Collapsing the browser changed ${key}`);
    }
    if (!originalCanvas || !await canvas.evaluate((element, original) => element === original, originalCanvas)
      || !sockets.some((socket) => viewerSockets.has(socket) && !socket.isClosed())) {
      throw new Error('Collapsing the browser replaced the noVNC canvas or WebSocket');
    }
    await originalCanvas.dispose();
    await clickCanvasWord(page, canvas, login, 'account');
    await typeCanvasText(page.keyboard, env.CLOUD_BROWSER_FIXTURE_USER);
    await page.keyboard.press('Tab');
    await typeCanvasText(page.keyboard, env.CLOUD_BROWSER_FIXTURE_PASSWORD);
    await page.keyboard.press('Tab');
    await page.keyboard.press('Space');

    await waitForFrame(page, canvas, 'synthetic account signed in', '02-signed-in.png');
    await panel.getByRole('button', { name: '交还给 Agent', exact: true }).click();
    await readonly.waitFor();
    await waitForFrame(page, canvas, 'synthetic action recorded', '03-recorded-readonly.png');
    await releaseViewerCheckpoint('action-frame');
    await page.getByText('CLOUD_BROWSER_E2E_PASSED', { exact: true }).waitFor({ timeout: 145_000 });
    const preview = panel.getByRole('status').filter({ hasText: /^任务已完成 · 只读$/ });
    await preview.waitFor();
    await checkpoint(page, 'verify', sessionId, handoff);
    // Reload so the final pixels have to arrive from a new preview connection.
    await page.reload();
    await preview.waitFor();
    await waitForFrame(page, canvas, 'synthetic action recorded', '04-result-preview.png');
    await verifyChatScrollIsolation(panel);
    const localPointer = await canvas.evaluate((element) => {
      const { x, y, width, height } = element.getBoundingClientRect();
      const target = document.elementFromPoint(x + width / 2, y + height / 2);
      return target?.closest('[data-view-only]') && getComputedStyle(target).cursor === 'default';
    });
    if (!localPointer) throw new Error('Read-only browser preview does not display the local pointer.');
    await page.screenshot({ path: resolve(artifacts, '04-portal-result-preview.png') });

    await panel.getByRole('button', { name: '关闭预览', exact: true }).click();
    await checkpoint(page, 'verify-closed', sessionId, handoff);
    await canvas.waitFor({ state: 'detached' });

    await header.getByRole('button', { name: '新对话', exact: true }).click();
    await page.waitForURL((url) => sessionIdFromUrl(url) && url.pathname.split('/').at(-1) !== sessionId);
    const restoredChatId = chatId();
    await showPanel();
    await manual.waitFor({ timeout: 145_000 });
    await navigateCanvas('/signed-in?profile_recovery=1');
    await waitForFrame(page, canvas, 'synthetic account restored', '05-restored-account.png');
    await checkpoint(page, 'verify-restored', restoredChatId, handoff);
    await panel.getByRole('button', { name: '更多操作', exact: true }).click();
    await page.getByRole('menuitem', { name: '停止浏览器', exact: true }).click();
    await page.getByRole('dialog').getByRole('button', { name: '停止浏览器', exact: true }).click();
    await canvas.waitFor({ state: 'detached' });
  } finally {
    await browser.close();
  }
}

main().catch((error) => {
  console.error(safeMessage(error));
  process.exitCode = 1;
});
