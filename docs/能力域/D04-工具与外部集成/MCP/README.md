# MCP 需求与技术方案

> 合并说明：本文由 2 份原始文档合并，内容保持原样，仅调整标题层级。

## MCP (Model Context Protocol) 需求文档

> 本文档定义 Agent Platform 的 MCP 协议集成需求，覆盖功能、安全、运维和用户体验。

---

### 1. 概述

#### 1.1 目标

通过 MCP 协议接入外部工具生态，使 Agent 能够调用第三方 MCP Server 提供的工具（如 GitHub、Notion、数据库、文件系统等），扩展 Agent 能力边界。

#### 1.2 核心原则

- **无差异体验**：MCP 工具与内置工具在 Agent 视角下无差异，LLM 无需区分工具来源
- 个人连接默认私有，成员可分享使用。租户管理员另可管理本租户公共连接。
- **错误隔离**：单个 MCP Server 崩溃不影响 Agent 主进程和其他 Server
- **安全性**：MCP Server 凭证（API Key、Token）加密存储，不暴露给 Agent

#### 1.3 传输协议

| 协议 | 描述 | 适用场景 | 状态 |
|------|------|---------|------|
| **SSE** | Server-Sent Events 长连接 | 旧版 MCP Server、需要持久连接 | ✅ 已实现 |
| **Streamable HTTP** | HTTP POST + 可选 SSE 流式响应 | 新版 MCP Server、无状态/有状态均可 | ✅ 已实现 |
| ~~stdio~~ | ~~本地进程 stdin/stdout~~ | ~~本地开发~~ | ❌ 不支持 |

---

### 2. 功能需求

#### 2.1 MCP Server 管理

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| F-MCP-01 | 成员可通过 Web UI 添加个人 MCP Server | P0 | ✅ |
| F-MCP-02 | 支持 SSE 传输类型 | P0 | ✅ |
| F-MCP-03 | 支持 Streamable HTTP 传输类型 | P0 | ✅ |
| F-MCP-04 | 配置服务端点 URL | P0 | ✅ |
| F-MCP-05 | 配置自定义 HTTP 请求头（用于认证等） | P0 | ✅ |
| F-MCP-06 | 为同一租户内存在同名工具的服务配置区分前缀 | P1 | ✅ |
| F-MCP-07 | 配置调用超时时间（5-600 秒） | P1 | ✅ |
| F-MCP-08 | 编辑 MCP Server 配置 | P0 | ✅ |
| F-MCP-09 | 删除 MCP Server（自动断开连接） | P0 | ✅ |
| F-MCP-10 | 启用/禁用 MCP Server | P1 | ✅ |
| F-MCP-11 | 刷新连接（重新连接并刷新工具列表） | P1 | ✅ |
| F-MCP-12 | 查看 MCP Server 提供的工具列表及参数 Schema | P1 | ✅ |
| F-MCP-13 | 创建时自动尝试连接并发现工具 | P0 | ✅ |

#### 2.2 工具发现与注册

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| F-MCP-20 | 连接 MCP Server 后自动发现工具（list_tools） | P0 | ✅ |
| F-MCP-21 | MCP 工具自动转换为 OpenAI function calling 格式 | P0 | ✅ |
| F-MCP-22 | MCP 工具注入 Agent 的 tools schema（每次 LLM 调用前） | P0 | ✅ |
| F-MCP-23 | 工具前缀自动应用（如 `github_create_issue`） | P1 | ✅ |
| F-MCP-24 | 工具列表 API 返回 MCP 工具（带 `category: mcp` 标识） | P1 | ✅ |
| F-MCP-25 | 不同租户可使用相同前缀和工具名，按执行租户路由到各自的服务 | P1 | ✅ |
| F-MCP-26 | 分页获取工具列表（当工具数量很大时） | P3 | ⬜ |

#### 2.3 工具调用

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| F-MCP-30 | Agent 调用 MCP 工具时，自动路由到对应 MCP Server | P0 | ✅ |
| F-MCP-31 | 工具调用结果返回给 Agent 作为 observation | P0 | ✅ |
| F-MCP-32 | 工具调用错误返回给 Agent 作为 error observation | P0 | ✅ |
| F-MCP-33 | 输出截断（超过 10,000 字符自动截断） | P1 | ✅ |
| F-MCP-34 | 支持 MCP 工具的 progress callback（长时间操作进度反馈） | P2 | ⬜ |
| F-MCP-35 | MCP 工具调用支持流式返回（Streamable HTTP 的 SSE 响应） | P2 | ⬜ |
| F-MCP-36 | MCP 工具调用记录审计日志（工具名、参数、结果、耗时） | P2 | ⬜ |

#### 2.4 MCP 资源（Resources）

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| F-MCP-40 | 发现 MCP Server 提供的 Resources（list_resources） | P3 | ⬜ |
| F-MCP-41 | Agent 可读取 MCP Resource 内容 | P3 | ⬜ |
| F-MCP-42 | MCP Resource 注入为 Agent 上下文 | P3 | ⬜ |

#### 2.5 MCP Prompts

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| F-MCP-50 | 发现 MCP Server 提供的 Prompts（list_prompts） | P3 | ⬜ |
| F-MCP-51 | Agent 可获取并应用 MCP Prompt 模板 | P3 | ⬜ |

---

### 3. 连接管理需求

#### 3.1 生命周期

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| C-MCP-01 | 应用启动时自动连接所有 `is_active=true` 的 MCP Server | P0 | ✅ |
| C-MCP-02 | 应用关闭时自动断开所有 MCP Server 连接 | P0 | ✅ |
| C-MCP-03 | 单个 Server 启动连接失败不阻塞应用启动 | P0 | ✅ |
| C-MCP-04 | 连接失败时记录错误信息到 `last_error` 字段 | P0 | ✅ |
| C-MCP-05 | 连接状态实时更新（connected / disconnected / error） | P1 | ✅ |

#### 3.2 错误恢复

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| C-MCP-10 | MCP Server 崩溃后自动断开连接，标记为 error 状态 | P0 | ✅ |
| C-MCP-11 | 自动重连机制（持续指数退避，重试间隔上限 60 秒） | P2 | ✅ |
| C-MCP-12 | 连接管理者可手动触发重连（refresh 按钮） | P1 | ✅ |
| C-MCP-13 | 连接超时自动断开（可配置超时时间） | P1 | ✅ |
| C-MCP-14 | Streamable HTTP 支持 session 恢复（断线重连） | P2 | ⬜ |

#### 3.3 连接池

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| C-MCP-20 | 每个 MCP Server 维护一个持久连接 | P0 | ✅ |
| C-MCP-21 | 支持并发调用同一 Server 的多个工具 | P1 | ✅ |
| C-MCP-22 | 连接健康检查（定期 ping） | P3 | ⬜ |

---

### 4. 安全需求

#### 4.1 认证与授权

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| S-MCP-01 | 按租户和配置权校验所有写入，按使用权过滤工具发现和调用 | P0 | ✅ |
| S-MCP-02 | 普通用户可通过 tools API 查看 MCP 工具列表（只读） | P1 | ✅ |
| S-MCP-03 | HTTP 请求头中的认证信息（Bearer Token 等）加密存储 | P2 | ⬜ |
| S-MCP-04 | MCP Server 凭证不暴露给 Agent（Agent 无法读取 headers） | P0 | ✅ |

#### 4.2 数据安全

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| S-MCP-10 | MCP 工具输出在注入 Prompt 前经过安全过滤 | P2 | ⬜ |
| S-MCP-11 | 防止 Prompt 注入（MCP Server 返回的内容可能包含恶意指令） | P2 | ⬜ |
| S-MCP-12 | MCP 工具输出标记信任边界（`<tool_result>` 标签） | P3 | ⬜ |

#### 4.3 网络安全

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| S-MCP-20 | 支持 HTTPS 端点连接 | P0 | ✅ |
| S-MCP-21 | 支持自定义 CA 证书（企业内网 MCP Server） | P3 | ⬜ |
| S-MCP-22 | 连接 URL 白名单/黑名单（限制可连接的外部服务） | P3 | ⬜ |

---

### 5. 可观测性需求

#### 5.1 状态监控

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| O-MCP-01 | Web UI 实时显示 MCP Server 连接状态 | P1 | ✅ |
| O-MCP-02 | Web UI 显示工具数量 | P1 | ✅ |
| O-MCP-03 | Web UI 显示最后错误信息 | P1 | ✅ |
| O-MCP-04 | Dashboard 显示 MCP Server 连接状态汇总 | P2 | ⬜ |
| O-MCP-05 | Health API 返回 MCP Server 状态 | P2 | ⬜ |

#### 5.2 日志与追踪

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| O-MCP-10 | 连接/断开事件结构化日志 | P0 | ✅ |
| O-MCP-11 | 工具发现事件结构化日志 | P0 | ✅ |
| O-MCP-12 | 工具调用事件结构化日志 | P1 | ⬜ |
| O-MCP-13 | 连接错误事件结构化日志 | P0 | ✅ |
| O-MCP-14 | MCP 工具调用纳入执行轨迹追踪 | P2 | ⬜ |

#### 5.3 统计

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| O-MCP-20 | MCP 工具调用次数统计 | P3 | ⬜ |
| O-MCP-21 | MCP 工具调用耗时统计 | P3 | ⬜ |
| O-MCP-22 | MCP 工具调用成功率统计 | P3 | ⬜ |

---

### 6. 用户体验需求

#### 6.1 Web UI

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| U-MCP-01 | 成员侧边栏显示 "MCP 服务" 菜单项 | P0 | ✅ |
| U-MCP-02 | MCP Server 列表以卡片网格展示 | P0 | ✅ |
| U-MCP-03 | 卡片显示：名称、传输类型、URL、状态、工具数量 | P0 | ✅ |
| U-MCP-04 | 添加/编辑 Modal 表单 | P0 | ✅ |
| U-MCP-05 | 删除确认弹窗 | P0 | ✅ |
| U-MCP-06 | 刷新连接按钮 | P1 | ✅ |
| U-MCP-07 | 查看工具详情（名称、描述、参数 Schema） | P1 | ✅ |
| U-MCP-08 | 错误信息在卡片内红色区域展示 | P1 | ✅ |
| U-MCP-09 | 禁用状态的 Server 卡片半透明 | P1 | ✅ |
| U-MCP-10 | 空状态引导（无 Server 时显示添加按钮） | P0 | ✅ |
| U-MCP-11 | 共享连接仅允许使用，配置入口仅管理者可见 | P0 | ✅ |
| U-MCP-12 | 连接测试按钮（添加前验证连通性） | P2 | ⬜ |
| U-MCP-13 | 工具搜索/过滤（当工具数量较多时） | P3 | ⬜ |

#### 6.2 国际化

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| U-MCP-20 | UI 文案中文支持 | P0 | ✅ |
| U-MCP-21 | UI 文案英文支持 | P3 | ⬜ |

---

### 7. 兼容性需求

#### 7.1 MCP 协议版本

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| P-MCP-01 | 支持 MCP 协议 2024-11-05 版本 | P0 | ✅ |
| P-MCP-02 | 支持 MCP 协议 2025-03-26 版本（最新） | P1 | ✅ |
| P-MCP-03 | 向后兼容旧版 MCP Server | P2 | ✅ |

#### 7.2 SDK 版本

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| P-MCP-10 | 使用 `mcp>=1.0.0` Python SDK | P0 | ✅ |
| P-MCP-11 | 当前版本 `mcp==1.27.1` | P0 | ✅ |

---

### 8. 配置需求

#### 8.1 数据库配置

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| G-MCP-01 | MCP Server 配置持久化到 `mcp_servers` 表 | P0 | ✅ |
| G-MCP-02 | 配置变更实时生效（无需重启） | P0 | ✅ |
| G-MCP-03 | 支持 `is_active` 开关控制 | P1 | ✅ |

#### 8.2 环境变量配置

| 编号 | 需求 | 优先级 | 状态 |
|------|------|--------|------|
| G-MCP-10 | 可选的环境变量全局 MCP 配置 | P3 | ⬜ |

> API 端点清单与数据模型见本文技术方案部分。

---

### 9. 实现状态总览

| 类别 | 已实现 | 待实现 | 总计 |
|------|--------|--------|------|
| 功能需求 (F) | 18 | 6 | 24 |
| 连接管理 (C) | 8 | 2 | 10 |
| 安全需求 (S) | 3 | 4 | 7 |
| 可观测性 (O) | 5 | 5 | 10 |
| 用户体验 (U) | 11 | 2 | 13 |
| 兼容性 (P) | 4 | 0 | 4 |
| 配置需求 (G) | 3 | 1 | 4 |
| **合计** | **52** | **20** | **72** |

---

### 10. 后续规划

#### Phase 2 — 增强

- 连接测试按钮
- MCP 工具调用进度回调
- 请求头加密存储
- Dashboard MCP 状态汇总

#### Phase 3 — 高级

- MCP Resources 支持
- MCP Prompts 支持
- Prompt 注入防护
- 连接健康检查
- 工具调用统计面板

#### Phase 4 — 运维

- 工具调用审计日志
- URL 白名单/黑名单
- 自定义 CA 证书
- 国际化支持

---

## MCP (Model Context Protocol) 技术方案

> 需求文档见本文第一部分。

---

### 1. API 端点清单

#### 已实现

| 方法 | 路径 | 描述 | 权限 |
|------|------|------|------|
| GET | `/api/admin/mcp-servers` | 列出本人有权管理或使用的连接 | 租户成员 |
| POST | `/api/admin/mcp-servers` | 创建 MCP Server | 成员可创建个人连接 |
| GET | `/api/admin/mcp-servers/{id}` | 获取单个 MCP Server | 连接管理者 |
| PUT | `/api/admin/mcp-servers/{id}` | 更新 MCP Server | 连接管理者 |
| DELETE | `/api/admin/mcp-servers/{id}` | 删除 MCP Server | 连接管理者 |
| POST | `/api/admin/mcp-servers/{id}/refresh` | 刷新连接 | 连接管理者 |
| GET | `/api/admin/mcp-servers/{id}/tools` | 查看工具列表 | 连接管理者 |
| GET | `/api/tools` | 列出所有工具（含 MCP） | 登录用户 |

---

连接管理者指个人连接所有者或租户公共连接所在租户的管理员。`admin` 路径前缀因兼容保留。共享使用者通过 `/api/tools` 发现可用工具，不能读取连接凭证。新连接使用隔离的工具名前缀，配置和实际请求的目标须符合公网 HTTP(S) 地址规则。

### 2. 数据模型

#### mcp_servers 表

| 字段 | 类型 | 说明 |
|------|------|------|
| id | UUID | 主键 |
| name | VARCHAR(128) | 显示名称 |
| transport_type | VARCHAR(32) | 传输类型：sse / streamable-http |
| url | VARCHAR(512) | 服务端点 URL |
| headers | JSONB | HTTP 请求头 |
| is_active | BOOLEAN | 是否启用 |
| tool_prefix | VARCHAR(32) | 工具名称前缀 |
| timeout | INTEGER | 调用超时（秒） |
| status | VARCHAR(32) | 连接状态 |
| last_error | TEXT | 最后错误信息 |
| created_at | TIMESTAMPTZ | 创建时间 |
| updated_at | TIMESTAMPTZ | 更新时间 |

### 3. 连接生命周期与取消

- 每个 `MCPServerConnection` 由一个专用 `asyncio.Task` 持有 transport 和 `ClientSession`，在该任务内按嵌套顺序进入、退出 SDK 上下文。SDK 内部使用 AnyIO task group，禁止在启动、HTTP 请求、重连或停机任务之间转移上下文的清理操作。
- `connect()` 等待初始化及工具发现完成；工具请求可以并发使用会话。`disconnect()` 通知持有任务退出，并等待清理完成，不直接调用 SDK 的 `__aexit__`。
- 启动被取消时终止尚未完成的初始化并回收资源；关闭期间屏蔽外层 AnyIO 取消和直接的 asyncio 取消，清理完成后继续传递调用方取消。传输任务故障只终止其连接，不取消原先创建连接的请求任务。
- 同一连接的生命周期操作互斥；并发过期调用根据失败会话身份合并重连。已删除连接禁止由旧调用重新连接。同一 Server 的管理操作也串行执行，避免并发替换遗留无人管理的连接。
- `MCPManager.start()` 在启动连接完成后启动恢复任务，每秒检查已配置但断开的服务。首次启动握手失败也保留目标配置，远端恢复后重新连接并发现工具，无需用户再次调用。失败后按 1、2、4、8、16、32、60 秒持续退避，单次握手最多 15 秒（或更短的服务配置超时）；不同服务并发恢复。删除、禁用和应用关闭会撤销重试并清理任务。
- 工具调用前遇到断开连接时尝试恢复，并遵守同一服务的退避窗口；并发调用共用一次恢复。自动刷新工具列表可以恢复失效连接，连接管理者手动刷新还会绕过退避窗口。恢复后更新工具路由，保留内置工具和其他服务的名称所有权。
- HTTP 5xx、408、429、网络异常、流关闭和包含这些异常的 SDK 异常组均可触发连接恢复。HTTP 状态异常或异常组中的工具调用结果可能不明确，因此只恢复连接，不自动重放该次调用，避免重复写入；明确的会话过期及原有网络异常恢复沿用一次重试。后台传输任务退出由恢复任务接管，工具列表缓存的 60 秒 TTL 不代替断线重连。
- 回归见 `backend/tests/test_mcp_lifecycle.py`，包括 SSE / Streamable HTTP 的真实 SDK 调用、取消、重连、跨任务关闭，以及关闭后取消回调停止调度的检查。

### 4. 工具 Schema 校验与故障隔离

- 在 OpenAI 兼容接口及 Anthropic 的 LLM 请求边界统一处理工具定义，覆盖流式、非流式调用，适用于内置、MCP 和自定义 HTTP 工具。实现位于 `backend/src/agent_platform/llm/tool_schema.py`。
- 仅修改本次请求的副本：将 Schema 数值约束（如 `minimum: "1"`）转换为数值；长度、数量约束要求非负整数。递归处理 `properties`、`$defs`、组合及数组子 Schema，不转换 `default`、`enum`、`const`、示例和扩展字段中的业务值。缺失根 `type` 时补为 `object`，空 Schema 补为空对象参数定义。
- 使用 `jsonschema` 校验 Schema 自身；声明标准 `$schema` 时使用对应草案，否则使用 Draft 2020-12。无法修复的定义从本次模型请求排除，其他工具与对话继续，不回写数据库和 MCP 缓存。
- 服务端仍返回明确的 `Invalid schema for function/tool '<工具名>'` 400 时，仅剔除请求中匹配的工具并重发；每次剔除一个工具，最多恢复本次请求的工具数量次。全部剔除后不携带工具。流式恢复仅限获取流之前；Anthropic 在进入流上下文时处理。输出开始后不重放，无明确工具名的错误和其他请求错误按原流程传播。
- 兼容转换记录 WARNING `llm_tool_schema_normalized`（工具名、模型、提供商、字段路径）；本地校验失败记录 ERROR `llm_tool_schema_invalid`；服务端拒绝后剔除重试记录 ERROR `llm_tool_schema_rejected`。日志仅保留定位元数据，不输出完整 Schema、描述、参数默认值或服务端原始错误正文。
- 回归见 `backend/tests/test_tool_schema.py`，覆盖数值字符串、嵌套 Schema、非法定义隔离、原始定义不变、日志内容、两类提供商四种调用入口，以及剔除重试边界。
