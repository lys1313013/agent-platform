// 业务资源由 HBuilderX 生成。只在 unpackage 内组装离线 SDK 工程，不修改 SDK 或源码 manifest。
import { execFileSync } from 'node:child_process'
import { copyFileSync, cpSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = fileURLToPath(new URL('../', import.meta.url))
const sdk = resolve(process.env.UNI_VAPOR_SDK || join(homedir(), 'Android/uni-app-x-vapor-5.39'))
const android = resolve(process.env.ANDROID_HOME || process.env.ANDROID_SDK_ROOT || join(homedir(), 'Android/sdk'))
const tools = join(android, 'build-tools/36.0.0')
const template = join(root, 'scripts/android')
const host = join(root, 'unpackage/local-android')
const dist = join(root, 'unpackage/dist/build/app-android')
const main = join(host, 'app/src/main')
const read = path => readFileSync(path, 'utf8')
const manifest = JSON.parse(read(join(dist, 'manifest.json')))
if (manifest['uni-app-x']?.compilerVersion !== '5.39' || !manifest['uni-app-x'].vapor) {
  throw Error('需要 HBuilderX 5.39 蒸汽模式的 Android 编译产物')
}
for (const path of [join(tools, 'apksigner'), join(android, 'platforms/android-36/android.jar'),
  join(sdk, 'SDK/libs/app-runtime-withicu-release.aar'), join(sdk, 'xvnativeproject/build.gradle')]) {
  if (!existsSync(path)) throw Error('缺少 ' + path)
}
mkdirSync(host, { recursive: true })
const lock = join(host, '.building')
mkdirSync(lock)
try {
  rmSync(main, { recursive:true, force:true })
  mkdirSync(join(main, 'java'), { recursive:true })
  const base = join(sdk, 'xvnativeproject')
  for (const file of ['gradle', 'gradle.properties', 'gradlew']) cpSync(join(base,file), join(host,file), { recursive:true })
  const wrapper = join(host, 'gradle/wrapper/gradle-wrapper.properties')
  const props = read(wrapper)
  if (!props.includes('/gradle-9.2.1-all.zip')) throw Error('请使用 5.39 SDK 的 Gradle 9.2.1')
  // 5.39 自带的校验值与 9.2.1-all 不匹配。只更正本次生成的 wrapper。
  writeFileSync(wrapper, props.replace(/^distributionSha256Sum=.+$/m,
    'distributionSha256Sum=f86344275d1b194688dd330abf9f6f2344cd02872ffee035f2d1ea2fd60cf7f3'))
  writeFileSync(join(host,'build.gradle'), read(join(base,'build.gradle')).replaceAll('../plugins/', () => join(sdk, 'plugins/').replaceAll("'", "\\'")))
  copyFileSync(join(template,'settings.gradle'), join(host,'settings.gradle'))
  copyFileSync(join(template,'app.gradle'), join(host,'app/build.gradle'))
  copyFileSync(join(template,'AndroidManifest.xml'), join(main,'AndroidManifest.xml'))
  cpSync(join(template,'res'), join(main,'res'), { recursive:true })
  manifest.id ||= '__UNI__AGENTPLATFORM'
  if (!/^__UNI__\w+$/.test(manifest.id)) throw Error('无效的 AppID')
  const www = join(main, 'assets/apps', manifest.id, 'www')
  cpSync(dist, www, { recursive:true })
  writeFileSync(join(www,'manifest.json'), JSON.stringify(manifest))
  writeFileSync(join(host,'app/manifest.json'), JSON.stringify(manifest))
  const args = ['--no-configuration-cache', ':app:assembleDebug']
  if (process.argv.includes('--offline')) args.push('--offline')
  execFileSync('sh', ['gradlew', ...args], { cwd:host, stdio:'inherit',
    env: { ...process.env, ANDROID_HOME:android, ANDROID_SDK_ROOT:android, UNI_VAPOR_SDK:sdk } })
  const apk = join(host,'app/build/outputs/apk/debug/app-debug.apk')
  execFileSync(join(tools,'apksigner'), ['verify',apk])
  const badging = execFileSync(join(tools, 'aapt'), ['dump', 'badging', apk], { encoding: 'utf8' })
  if (!badging.startsWith("package: name='dev.agentplatform.mobile' ")) {
    throw Error('APK 应用 ID 不符合移动端配置')
  }
  if (!badging.split(/\r?\n/).includes(`application-label:'${manifest.name}'`)) {
    throw Error('APK 应用名称与 manifest.json 不一致')
  }
  const output = join(root, 'unpackage/agent-platform-mobile-debug.apk')
  copyFileSync(apk, output)
  console.log('Android 调试包已通过签名和应用名称检查', manifest.name, output)
} finally { rmSync(lock, { recursive:true, force:true }) }
