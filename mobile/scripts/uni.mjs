import { spawn } from 'node:child_process'
import { existsSync, readFileSync, readdirSync } from 'node:fs'
import { resolve, dirname } from 'node:path'
import { stripVTControlCharacters } from 'node:util'
import { fileURLToPath } from 'node:url'

const root = dirname(dirname(fileURLToPath(import.meta.url)))
const [platform, action] = process.argv.slice(2)
const dev = action === '--dev'
const web = platform === 'web'
if (!['web', 'app-ios', 'app-android'].includes(platform)) throw new Error('请选择 web、app-ios 或 app-android')
const plugins = process.env.UNI_HBUILDERX_PLUGINS || '/Applications/HBuilderX.app/Contents/HBuilderX/plugins'
const cwd = web ? root : resolve(plugins, 'uniapp-cli-vite')
const cli = resolve(cwd, 'node_modules/@dcloudio/vite-plugin-uni/bin/uni.js')
if (!existsSync(cli)) throw new Error(web ? '请先运行 pnpm install' : '请安装 HBuilderX 编译插件并设置 UNI_HBUILDERX_PLUGINS')
const env = {
  ...process.env,
  UNI_INPUT_DIR: root,
  UNI_OUTPUT_DIR: resolve(root, 'unpackage', 'dist', dev ? 'dev' : 'build', platform),
  UNI_APP_X: 'true',
  UNI_APP_X_VAPOR: 'true',
  UNI_APP_STYLE_ISOLATION_VERSION: '2',
  ...(web ? {} : { UNI_PLATFORM: 'app', UNI_APP_PLATFORM: platform.slice(4), UNI_HBUILDERX_PLUGINS: plugins, UNI_APP_X_VAPOR_RENDER_TARGET: 'bytecode' })
}
const args = [cli, ...(dev ? [] : ['build']), '-p', platform, ...(web ? ['--config', 'vite.web.cts'] : [])]
const child = spawn(process.execPath, args, { env, cwd, stdio: ['inherit', 'pipe', 'pipe'] })
let log = ''
for (const stream of ['stdout', 'stderr']) {
  child[stream].setEncoding('utf8')
  child[stream].on('data', text => {
    if (!dev) log += text
    process[stream].write(text)
  })
}
for (const name of ['SIGINT', 'SIGTERM']) process.on(name, () => child.kill(name))
child.on('close', status => {
  // 部分编译插件报错后 CLI 仍以 0 退出，例如原生 CSS 不支持的属性。
  const output = stripVTControlCharacters(log)
  const artifacts = web ? ['index.html', 'assets'] : ['app-service.js', 'manifest.json', 'bytes']
  const missing = artifacts.filter(name => !existsSync(resolve(env.UNI_OUTPUT_DIR, name)))
  if (!dev && !web && !missing.length) {
    const manifest = JSON.parse(readFileSync(resolve(env.UNI_OUTPUT_DIR, 'manifest.json'), 'utf8'))
    if (!manifest['uni-app-x']?.vapor || !manifest[platform]) missing.push('原生平台或蒸汽模式不匹配')
    const bytes = readdirSync(resolve(env.UNI_OUTPUT_DIR, 'bytes'))
    if (!bytes.some(name => name.endsWith('.bytes'))) missing.push('缺少页面字节码')
  }
  if (status !== 0) process.exitCode = status ?? 1
  else if (!dev && (missing.length || /ERROR:|error TS\d+|Build failed|Cannot find module|failed to open/i.test(output) || !output.includes('蒸汽模式'))) {
    console.error('蒸汽模式编译检查失败', missing.join(', '))
    process.exitCode = 1
  }
})
