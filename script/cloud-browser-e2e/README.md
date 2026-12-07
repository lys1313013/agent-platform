# 云浏览器接管实机验收

使用全新的隔离平台数据库、空的云浏览器 Node 和真实 Chromium Worker。模型由本目录的 OpenAI Chat Completions 夹具提供。目标站点只有合成表单与计数器。每次测试前重建夹具进程以清空计数器、画面检查点及合成票据，并使用新聊天会话。夹具只对本次测试签发有效期 30 分钟的 HTTP-only 合成登录 cookie。

## 准备

1. 在隔离环境中启动后端、门户与云浏览器 Node。使用有模型管理权限的测试平台账户，准备 `CLOUD_BROWSER_PLATFORM_USER` 和 `CLOUD_BROWSER_PLATFORM_PASSWORD` 环境变量。
2. 生成独立的合成账号和口令，分别设置 `CLOUD_BROWSER_FIXTURE_USER` 与 `CLOUD_BROWSER_FIXTURE_PASSWORD`。请使用至少 12 位 ASCII 字母、数字或连字符。
3. 在仅用于测试的 Docker WAN 网络上运行夹具。将 `login.cloud-browser.test` 设为夹具容器的网络别名并分配隔离网络内可通过原有公网判定的静态测试地址。保持生产出口规则和 Worker 的内部网络隔离。供平台后端调用的端口只能发布到宿主机回环地址，例如 `127.0.0.1:18178`。夹具容器入口为 `python /fixture.py --listen 0.0.0.0 --port 80 --target-origin http://login.cloud-browser.test`。
4. 将测试智能体和模型写入隔离平台。脚本默认使用 `http://127.0.0.1:18100` 的后端和 `http://127.0.0.1:18178` 的夹具。回环端口可以通过 `--backend` 和 `--fixture` 修改。

```sh
CLOUD_BROWSER_E2E_DISPOSABLE_STACK=1 python3 script/cloud-browser-e2e/acceptance.py seed
```

## 运行

1. 登录门户，选中私有智能体 **Cloud Browser Acceptance**。点击聊天右上角的「打开云端浏览器」，确认右侧出现可操作的 Chromium，输入框上方没有云浏览器配置或身份控件。通过右侧 Chromium 的地址栏打开 `http://login.cloud-browser.test/manual-checkpoint`（用夹具实际域名），看到 **Synthetic manual browser ready** 后发送 `CLOUD_BROWSER_E2E 打开测试登录页，等待我接管并登录，交还后记录一次操作`。
2. 等待聊天进入人工处理。确认右侧 noVNC 画面出现 **Synthetic sign in**，并记录门户 URL 或聊天网络请求中的会话 ID。用下列命令校验初始 ChatRun 已持久化为 `browser_handoff`，会话默认允许访问公开网站、浏览器等待用户、交接原因为 `login`、模型未显式请求接管，且站点操作计数为零。保存输出中的 `run` 和 `browser_id`。

   ```sh
   python3 script/cloud-browser-e2e/acceptance.py checkpoint --session-id <session_uuid>
   ```

3. 从门户点击接管，收起再展开右栏，确认「人工控制」状态和原登录页面都保留。在右侧画面内用键盘和鼠标输入合成账号和口令并点击 **Sign in**。看到 **Synthetic account signed in** 后，从门户交还控制。测试程序只观察记录，录入凭据与点击登录由实际浏览器画面完成。
4. 等待智能体根据新观察点击 **Record one action**。右侧应出现 **Synthetic action recorded**，聊天应出现 `CLOUD_BROWSER_E2E_PASSED`。
5. 聊天完成后，在「任务已完成 · 只读」的只读画面中确认仍能看到 **Synthetic action recorded**。执行下列校验，确认同一会话只允许查看和关闭，预览有效期最多 15 分钟，同时检查续跑 ChatRun、持久化私密回复、两次 ChatRun 的留存 SSE、一次登录和一次站点操作。模型请求、私密聊天和留存 SSE 中的测试账号与口令均须出现零次。

   ```sh
   python3 script/cloud-browser-e2e/acceptance.py verify --session-id <session_uuid> \
     --source-run-id <initial_run_uuid> --browser-id <browser_uuid>
   ```

6. 点击「关闭预览」，确认画面消失。再次审核浏览器已按用户操作关闭、资料已保存，且聊天和站点记录仍可核验。

   ```sh
   python3 script/cloud-browser-e2e/acceptance.py verify-closed --session-id <session_uuid> \
     --source-run-id <initial_run_uuid> --browser-id <browser_uuid>
   ```

7. 在同一用户和租户下新建独立聊天，点击右上的「打开云端浏览器」。在新 Chromium 地址栏打开 `http://login.cloud-browser.test/signed-in?profile_recovery=1`（用夹具实际域名）。看到 **Synthetic account restored** 后执行以下命令。核对浏览器 ID 与第一段不同、新聊天未发过消息、夹具总登录和站点操作仍各一次。完成后停止第二个浏览器。

   ```sh
   python3 script/cloud-browser-e2e/acceptance.py verify-restored --session-id <new_session_uuid> \
     --browser-id <original_browser_uuid>
   ```

## 自动化操作门户

安装前端项目依赖，并确认本机可以加载 Playwright、Chrome 和 `tesseract`。自动化通过像素画面定位表单标签，点击和键盘输入都经过门户的 noVNC 画布。夹具为自动化在两个模型回复前各等待最多 40 秒。驱动先通过右上角按钮开启 Chromium，在发消息前手动导航至合成站点，再确认 Agent 沿用同一个浏览器。接管时收起并展开右侧栏，核对画布、WebSocket、控制 epoch、交接和 ChatRun 均保留。驱动从人工控制模式完成合成登录，交还后等待 Agent 点击按钮，刷新门户验证只读画面，关闭预览确认资料已保存。随后在第二个聊天打开独立 Chromium，直接访问同一站点的已登录账号页，核对恢复成功且无需重复登录。截图避开凭据输入阶段。

```sh
CLOUD_BROWSER_E2E_DISPOSABLE_STACK=1 CLOUD_BROWSER_E2E_HEADED=1 \
  node script/cloud-browser-e2e/portal.mjs \
  --agent-id <seed_output_agent_uuid> --artifacts <absolute_output_directory>
```

自动化默认连接 `http://127.0.0.1:18117`。用 `--portal`、`--backend` 或 `--fixture` 覆盖隔离环境的地址。登录站点地址由夹具进程的 `--target-origin` 指定。省略 `CLOUD_BROWSER_E2E_HEADED` 时使用无头的门户浏览器。两种模式均通过实际的 noVNC WebSocket 控制远程 Chromium。

设置 `CLOUD_BROWSER_E2E_RECONNECT=1` 可同时验证等待接管时刷新门户，以及人工画面已连接后刷新引起控制 WebSocket 断开。驱动确认相同的浏览器、交接和 ChatRun 记录保留，控制 epoch 在断开后递增，重新接管时仍能看到原登录页。最终审计要求登录页只加载一次。

隔离 TLS 验收可用 `--portal https://localhost:<port>`，并按需设置 `CLOUD_BROWSER_E2E_TLS_SPKI` 为测试证书公钥的单个 Base64 SHA-256 指纹，供本次 Chromium 识别。

## 本机预览演示

在现有演示环境使用以下命令启动仅监听回环地址的预览模型。沿用平台的 `http://127.0.0.1:18179/v1` 模型配置。其他 Chat Completions 请求继续转发给 `127.0.0.1:18178`。

```sh
python3 script/cloud-browser-e2e/preview_model.py
```

点击聊天右上角的「打开云端浏览器」，然后发送以下消息。

```text
云浏览器预览，请打开 https://example.com/，等我交还后告诉我当前页标题
```

接管并交还同一浏览器。模型会调用 `cloud_browser_observe`，使用工具回执中的实时标题回答。随后可查看「任务已完成 · 只读」的画面，并使用「关闭预览」释放浏览器。
