# AIO 智能体移动端

面向平台成员的消费端。采用 uni-app x 蒸汽模式、Vue 3、TypeScript、`.uvue` 和 pnpm。H5、Android 和 iOS 共用页面，直接访问现有 FastAPI 服务。智能体列表及详情只读取脱敏的 `/api/portal/agents` 接口。

## 启动 H5

使用 Node.js 22.18+ 和 pnpm 10.20.0。从仓库根目录执行以下命令。

```bash
cd mobile
pnpm install --frozen-lockfile
pnpm dev
```

访问 [本地移动端](http://localhost:1718/)。后端默认使用 `http://127.0.0.1:8100`，可在启动时指定 `VITE_API_PROXY_TARGET`。H5 开发代理和生产反向代理都需保留 `/api` 前缀。执行 `pnpm build` 后将 `unpackage/dist/build/web/` 部署到站点根路径。使用 hash 路由，代理需关闭事件流响应缓冲，允许长连接与图片上传。

## Android 和 iOS

用 HBuilderX 打开本目录。原生构建使用 HBuilderX 5.39 的 `uniapp-cli-vite` 插件。默认插件目录为 `/Applications/HBuilderX.app/Contents/HBuilderX/plugins`，其他位置通过 `UNI_HBUILDERX_PLUGINS` 指定。Web 编译器独立锁定在 5.41 alpha。

```bash
pnpm build:android
pnpm build:ios
pnpm build:apk
```

- 前两条命令分别编译原生资源到 `unpackage/dist/build/app-android/` 和 `unpackage/dist/build/app-ios/`。
- 最后一条命令重新编译 Android 资源，用离线 SDK 组装并检查调试签名，生成 `unpackage/aio-agent-mobile-debug.apk`。调试包应用 ID 为 `top.aiolife.agentmobile`，支持 ARM64、Android 7.0 及以上。已缓存 Gradle 依赖时可用 `pnpm build:apk --offline`。
- 打包依赖 JDK 17+、Android SDK 36 和 Build Tools 36.0.0。默认 SDK 目录分别为 `~/Android/sdk` 和 `~/Android/uni-app-x-vapor-5.39`，可通过 `ANDROID_HOME` 和 `UNI_VAPOR_SDK` 指定。Android 需要使用带 ICU 的运行库 `app-runtime-withicu-release.aar`。默认精简运行库不支持 Markdown 解析器的 Unicode 正则，可能在启动时退出。离线脚本已选用 ICU 版本。
- App 默认连接 `https://agent.aiolife.top/api`。点登录页右上角齿轮或进入「我的 → 设置」可修改服务地址。输入域名会补齐 HTTPS 和 `/api`，点击「保存」后生效。选择「恢复默认」后还需保存。已保存的自定义地址在升级时保留，齿轮旁会显示蓝点。已登录时切换服务将提示退出当前账号，重新登录后使用新地址。H5 固定使用同源 `/api`。
- Android 官方模拟器访问宿主机使用 `http://10.0.2.2:8100/api`。真机调试也可通过 `adb reverse tcp:8100 tcp:8100` 后填 `http://127.0.0.1:8100/api`。其他远程地址需使用 HTTPS。
- 正式发行另需申请 DCloud AppID，配置包名或 Bundle ID、签名、相册和相机用途说明等。当前离线脚本只生成本地调试包。请勿将调试包作为正式版本分发。

## 功能

| 入口 | 功能 |
| --- | --- |
| 账号 | 登录、注册、退出、凭证刷新、切换租户、亮暗主题 |
| 智能体 | 搜索、收藏、欢迎语、推荐问题、发起对话 |
| 对话 | 搜索、重命名、置顶、归档、删除、分页历史和新建会话 |
| 单聊 | 中文流式输出、基础 Markdown、代码复制、表格、图片、编辑重发、消息排队、思考和工具记录、委派进度、停止与按服务端许可续跑 |
| 聊天室 | 新建房间、邀请最多 5 个智能体、默认回答、点名单个成员或全体回答、订阅快照、停止与确认 |
| 任务 | 只读查看本人任务、执行结果和错误 |
| 我的技能 | 查看用户可访问的技能说明、版本、内容和附件名称 |

单聊和聊天室支持批准、单选、多选、自由输入和表格确认。每条消息最多 4 张图片，单张上限 10 MB，后端校验图片格式与归属。普通聊天只展示绑定智能体的 `source=chat` 会话，排除浏览器私密会话。管理配置、浏览器接管、工作区文件管理和推送未纳入本版。

## 状态和权限

- H5 凭证仅保留在当前标签页的 `sessionStorage`。App 凭证只驻留内存，进程退出后需重新登录。本机保存服务地址、主题和按服务地址、用户、租户区分的收藏。
- 认证请求携带 Bearer 凭证，已知时加上 `X-Expected-User-ID` 和 `X-Expected-Tenant-ID`。授权与执行租户由后端校验。账号或租户改变后旧请求和订阅失效。
- 首页标签第一次打开才加载，各自保留列表、滚动位置和筛选。30 秒内返回复用结果，过期后在下次显示时后台刷新。刷新同一个列表期间已有卡片仍可点击，切换查询时清空旧结果。可随时点击右上角刷新。新建、发送或修改会话后会更新对话列表。
- 智能体列表和详情具有相同的门户展示字段。进入对话时优先使用当前服务、账号和租户下的内存数据，超过 30 秒时再校验详情。打开历史会话时并行获取历史消息、运行状态和必要的智能体详情。实际会话访问和执行始终由服务端授权。
- 单聊通过 `POST /api/chat/stream` 发起。Web 使用 fetch，App 使用 `uni.request` 分块读取。切到后台或离开页面只断开订阅，停止按钮单独请求服务端。恢复时查询当前任务，从序号零回放运行中的事件，按序号去重。不会自动重发启动任务的请求。
- 草稿和待发送队列仅用于当前对话页面。离开页面后未发送内容不会持久化。连接异常时先核对已保存消息，避免重复提交。
- Markdown 解析使用 marked，只渲染文本节点。链接可手动复制，模型输出的 HTML 及远程图片不会自动加载。

## 验证

在 `mobile/` 下运行。浏览器测试启动独立的本地预览服务，所有业务请求使用测试数据，不调用实际模型。

```bash
pnpm lint
pnpm test
pnpm build
pnpm exec playwright install chromium webkit
pnpm test:e2e
```

单元测试覆盖流式分块、任务回放、快照合并、确认表格、Markdown 和账号隔离。浏览器测试覆盖窄屏 Chromium 和移动 WebKit。原生调试还应验证真机键盘、图片授权、前后台切换、弱网以及长时间运行中的任务恢复。

### 原生对话页回归

Vapor 的原生列表渲染要求 `v-for` 收到数组。推荐问题、工具调用、附件、确认选项等接口字段可能为空，需要在模板或计算属性里转成空数组。H5 会忽略空值，单跑浏览器测试无法发现这类原生崩溃。

```bash
pnpm build:android && pnpm test:vapor
pnpm build:ios && pnpm test:vapor app-ios
```

`tests/vapor-render.mjs` 加载刚编译的 `app-service.js`，用模拟接口和共享数据适配器检查登录后打开对话时的列表输入，覆盖推荐问题为空、字段缺失、空数组、正常列表和空聊天室。它不执行原生视图字节码。真机回归时还应打开没有推荐问题的智能体，确认输入框可用，返回列表后能再次进入对话且仍处于登录状态。
