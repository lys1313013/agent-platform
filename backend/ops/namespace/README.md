# 已有部署的命名空间切换

新部署可以直接使用当前配置。已有部署应先在副本上演练，再停写切换。应用不会自动迁移数据，也不会回读旧前缀。

## 切换前

1. 暂停调度、渠道接收和新会话，等运行中的任务结束。用原版本完成工作区同步、关闭沙箱和云浏览器会话，确认浏览器配置已保存。旧标签的容器不能由新版本接管。
2. 记录实际数据库名、卷名、存储桶、节点状态卷、密钥配置和原版本号。备份 PostgreSQL、对象存储和云浏览器状态卷。不要在确认目标前启动新服务，也不要执行 `down -v`。
3. 准备独立的迁移副本。数据库默认名为 `agent_platform`，基础服务卷默认是 `agent-platform-base_pgdata`、`agent-platform-base_minio_data`。配置 `POSTGRES_DB`、`POSTGRES_VOLUME_NAME`、`MINIO_VOLUME_NAME`、`DATABASE_URL` 时确保指向同一套数据。修改 `POSTGRES_DB` 不会重命名已初始化的数据库。
4. 将对象和 Content-Type 一起复制到目标桶，核对对象数量与内容。默认工作区桶为 `agent-platform`，由 `STORAGE_WORKSPACE_BUCKET` 指定。技能压缩包另用 `STORAGE_BUCKET`。云浏览器通过 `CLOUD_BROWSER_STATE_VOLUME` 指定状态卷，并使用与该卷匹配的 `CLOUD_BROWSER_PROFILE_STORE_KEY`。
5. 旧版和新版不能同时调度。Redis 的登录限流、任务事件、聊天通知和定时任务认领键已换前缀。避开调度触发窗口，检查已有执行记录，不重放跨版本的创建请求。已有任务主键不变，新的请求标识按新命名空间生成。

## 离线校验与转换

从 `backend/` 运行。配置目标副本的数据库和对象存储连接，保留加密原数据时使用的 `CREDENTIALS_KEY`，原配置为空时使用原 `JWT_SECRET`。在终端给 `SOURCE_NAMESPACE` 赋值，取原版本登录限流 Redis 键第一个冒号之前的小写短前缀。不要填数据库名、完整桶名或密钥。

```bash
uv run python -m ops.namespace.convert credentials --source-namespace "${SOURCE_NAMESPACE:?}"
uv run python -m ops.namespace.convert markers --source-namespace "${SOURCE_NAMESPACE:?}"
```

默认只检查。确认目标和数量正确后，分别追加 `--apply` 执行，再次只读检查应显示零条待转换。错误的前缀会让旧标记匹配数为零，因此应先核对源前缀和已知删除记录。

- `credentials` 在单个事务里校验并重新加密模型、渠道、待处理渠道事件的响应密钥、MCP 请求头、远程工具认证和 Web 搜索凭证。需要能读取全部目标行的维护账号。失败时回滚，不输出秘密值。运行时拒绝无法解密的版本化凭证。
- `markers` 仅处理工作区内路径、类型、长度和内容都匹配的删除标记。按 ETag 条件写入并验证，遇到冲突停止。对象存储没有跨对象事务，排查后可重跑。

## 验收与回退

用同一版本部署后端、沙箱代理和云浏览器节点。检查服务健康、租户与工作区文件、已删除文件不可见、凭证调用、浏览器配置和下一次定时任务。Redis 中的临时事件不会跨版本续传。Langfuse 已有部署应核对目标组织、项目和服务地址。

切换失败时停止新版本，用原配置和未改动的原数据恢复原版本。不要让旧服务读取已转换的凭证和删除标记。切换后若已产生新写入，先核对差异并保存增量。
