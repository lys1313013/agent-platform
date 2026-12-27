// Run the compiled app-service.js with a small shared-data adapter. H5 silently
// accepts null v-for sources, while the native Vapor adapter expects an array.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { runInNewContext } from 'node:vm'
import * as vue from 'vue'

const target = process.argv[2] || 'app-android'
assert.ok(['app-android', 'app-ios'].includes(target))
const source = readFileSync(new URL('../unpackage/dist/build/' + target + '/app-service.js', import.meta.url), 'utf8')
const noop = () => {}
const pass = value => value

test(target + ' 发行配置与登录页使用统一的平台名称', () => {
  const path = new URL('../unpackage/dist/build/' + target + '/manifest.json', import.meta.url)
  const { name } = JSON.parse(readFileSync(path, 'utf8'))
  assert.equal(name, '智能体平台')
  const { components, texts } = createRuntime()
  components['components/Login.uvue'].setup({}, { emit: noop })()
  assert.ok(texts.includes(name))
})

test(target + ' 原生包包含操作菜单和确认弹窗', () => {
  const path = new URL('../unpackage/dist/build/' + target + '/manifest.json', import.meta.url)
  const modules = JSON.parse(readFileSync(path, 'utf8'))[target].distribute.modules
  for (const name of ['uni-actionSheet', 'uni-modal']) assert.ok(Object.hasOwn(modules, name), name)
})

function createRuntime(agent) {
  const components = {}, hooks = {}, fields = [], texts = []
  const component = (type, key, props) => {
    if (type?.__name === 'Field') fields.push(props)
    return { sharedData: {} }
  }
  const Vue = {
    ...vue,
    getCurrentInstance: () => ({}), onBeforeUnmount: noop, onUnmounted: noop, resolveComponent: pass,
    injectHook(name, hook) { hooks[name] = hook },
    defineVaporSharedDataComponent(type) { components[type.__filename] = type; return type },
    createSSRApp: () => ({ mount: noop }),
    useSharedDataRenderer: noop, useSharedDataScope: noop, useSharedDataPageId: noop,
    withSharedDataVaporCtx: pass, withSharedDataPage: pass, withSharedDataComponent: pass,
    useSharedDataPageOptions: pass, useSharedDataComponentOptions: pass,
    createSharedDataComponent: component, createSharedDataComponentWithFallback: component,
    renderSharedDataEffect: fn => fn(),
    setSharedDataDynamicProps: noop, setSharedDataEvent: noop, setSharedDataAttr: noop, setSharedDataClass: noop,
    setSharedData(scope, key, value) {
      if (typeof value === 'string') texts.push(value)
      return value
    },
    toSharedDataBoolean: Boolean, toSharedDataString: String,
    createSharedDataIf: (condition, yes, no) => condition() ? yes() : no?.(),
    setSharedDataScoped: (scope, key, value) => value,
    createSharedDataVFor: (scope, create) => create,
    createSharedDataFor(create, getItems, render) {
      const items = getItems()
      assert.ok(Array.isArray(items), '原生 v-for 必须接收数组，实际收到 ' + String(items))
      items.forEach((item, i) => render(create(), vue.ref(item), vue.ref(i)))
    },
  }
  const claims = Buffer.from(JSON.stringify({ sub: 'qa', exp: Date.now() / 1000 + 3600 })).toString('base64url')
  const responses = {
    '/auth/login': { access_token: 'mock.' + claims + '.test', refresh_token: 'mock' },
    '/settings/profile': { tenant_id: 't', tenant_role: 'member' },
    '/portal/agents/a': agent,
    '/rooms/r': { id: 'r', title: '聊天室', goal: '讨论计划', revision: 0, messages: [], tasks: [], runs: [], members: [] },
  }
  const uni = {
    request({ url, success }) {
      const path = new URL(url).pathname.slice(4)
      if (path === '/rooms/r/events') return { onHeadersReceived: noop, onChunkReceived: noop, abort: noop }
      assert.ok(Object.hasOwn(responses, path), '意外请求 ' + path)
      success({ statusCode: 200, data: responses[path] })
    },
    base64ToArrayBuffer: value => Uint8Array.from(Buffer.from(value, 'base64')).buffer,
    reLaunch: () => assert.fail('打开对话时意外跳转'),
  }
  class SharedData {}
  runInNewContext(source, {
    Vue, uni, setTimeout, clearTimeout, getApp: () => ({}), __definePage: noop,
    UniDynamicSharedDataPage: SharedData, UniDynamicSharedDataComponent: SharedData, UniDynamicSharedData: SharedData,
  }, { filename: target + '/app-service.js', timeout: 5000 })
  return { components, fields, hooks, texts }
}

for (const [scenario, prompts] of [
  ['无推荐问题', null], ['未提供推荐问题', undefined], ['空数组', []],
  ['有推荐问题', [{ label: '制定计划' }, { label: '总结会议' }]], ['空聊天室', undefined],
]) {
  test(target + ' 登录后进入对话 · ' + scenario, async () => {
    const room = scenario === '空聊天室'
    const agent = { id: 'a', name: '助手', description: null, welcome_message: null }
    if (prompts !== undefined) agent.starter_prompts = prompts
    const { components, fields, hooks, texts } = createRuntime(agent)
    components['components/Login.uvue'].setup({}, { emit: noop })()
    fields[0]['onUpdate:modelValue']()('qa')
    fields[1]['onUpdate:modelValue']()('test')
    await fields[1].onConfirm()()
    const render = components['pages/chat/index.uvue'].setup({})
    hooks.onLoad(room ? { room: 'r' } : { agent: 'a' })
    hooks.onShow()
    await new Promise(resolve => setImmediate(resolve))
    try {
      render()
      assert.ok(texts.includes(room ? '讨论计划' : '今天想聊些什么？'))
      for (const prompt of prompts || []) assert.ok(texts.includes(prompt.label))
    } finally { hooks.onHide() }
  })
}
