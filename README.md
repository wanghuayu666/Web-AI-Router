# Web AI Router

> **🆕 现在有 App 版本了：[荔枝Pro / LycheePro](https://github.com/wanghuayu666/LycheePro)**
> 独立桌面应用（macOS / Windows 均有安装包，下载即用），不需要浏览器扩展、不需要 Python，多账号网页 AI 聚合 + 本地 Agent 执行照旧全部在本机完成。升级点与安装包见仓库 README。

**Web AI Router** 是一个开源、本地优先（Local-First）的多浏览器网页 AI 调度与本地执行 Agent 编排平台。

它将你在浏览器中登录的多个网页版大模型汇聚到统一的本地控制台，并与本地或远端执行 Agent 打通，实现 **「网页 AI 规划决策 → 执行 Agent 真实落地 → 网页 AI 自动验收交付」** 的完整闭环。零邮件依赖、零第三方云端中转、所有数据留存在本机。

> **版本演进**：本项目是原 [**Agent File Bridge (v1)**](./agent-bridge-github/README.md) 的架构升级版，从「共享目录状态机 + 邮件触发」升级为「多浏览器网页 AI 聚合 + 独立本地控制台 + 多驱动 Agent 编排」。原版文档与可复现蓝图已完整归档于 [`agent-bridge-github/`](./agent-bridge-github/) 目录中。

![Web AI Router 控制台界面](assets/console-screenshot.png)

## 一、核心功能

### 1. 多浏览器网页 AI 聚合与调度
- **五大平台开箱支持**：支持 Gemini、ChatGPT、Claude、Grok（含 X 端 Grok）、DeepSeek，适配所有 Chromium 内核浏览器（Chrome、Edge、Brave、Arc、Vivaldi、Opera 等），自动轮询调度或随时指定任意节点对话。

### 2. 独立本地控制台
- **统一交互与实时流式**：独立 Web 控制台集中管理所有在线 AI 与执行任务，支持全平台实时逐字流式输出与深度思考过程自动折展。
- **零第三方依赖**：后端纯 Python 标准库（asyncio + SQLite），前端原生 HTML / CSS / JS，数据全部本地隔离存储于 `~/.webai-router/`，支持一键启停与开机常驻。

### 3. 多 Agent 协同执行与自动验收
- **多种执行端通用接入**：支持 Hermes API Server、DeepSeek Harness（ACP）、本机 CLI（Claude Code / Codex / Hermes CLI 等）、SSH、WebSocket 远端执行端及文件队列，内置真模型探活「测试连接」。
- **自动化任务闭环**：网页 AI 输出结构化任务单后自动派发给对应 Agent 执行（高危操作需人工审批），完成后由网页 AI 自动整理为带表格与风险提示的完整中文验收报告。

## 二、实现原理

项目采用 **「浏览器扩展桥接层 → 本地异步路由中心 → 可插拔执行驱动层」** 三层解耦架构：

1. **输入调度与实时流捕获**：用户在控制台发问 → 路由中心选出可用 AI 标签页 → 扩展将内容注入页面输入框并触发发送 → 原生网络层解析流式分片，将思考链与正文实时推送回控制台。
2. **规划派单与执行**：开启「自动派单」后，需要真实操作的请求由网页 AI 生成结构化任务单 → 路由中心校验风险等级并投递给对应执行驱动（高危任务进入人工审批队列）。
3. **自动验收交付**：执行端回流实时日志与结果汇报 → 路由中心自动将完整汇报交由在线网页 AI 审阅并输出验收报告卡片（无在线网页 AI 时自动降级为本地 Markdown 表格渲染）。

## 三、使用方法

### 方式 A：交给 AI Agent 一键部署并自动连通本地 Agent（推荐）

如果你正在使用 Hermes、Claude Code、Codex、Cursor 等本地 AI Agent，直接把下面这段提示词复制发给它即可——它会替你启动服务，并**直接把你本机的执行 Agent 自动接通到 Web AI Router 并完成真模型测试**：

```text
请帮我部署当前目录下的 Web AI Router，并直接帮我把本机的执行 Agent 连通接入，按以下步骤执行：
1. 环境与启动：检查本机 Python >= 3.9，确认 router/router.py 与 extension/manifest.json 完整；在后台启动 router/router.py（默认端口 18865，数据目录 ~/.webai-router，如遇端口占用先向我报告占用进程，切勿修改项目源码）。
2. 自动探测本机执行 Agent：检查本机是否运行或安装了 Hermes API Server（常见端口 8642 或 ~/.hermes/.env）、DeepSeek Harness（ACP）、Claude Code、Codex 或 Hermes CLI（优先接入我当前正在使用的执行 Agent，也可把已安装的多个一起接入）。
3. 自动写入并连通执行 Agent：读取 ~/.webai-router 中的本地访问令牌（或直接按规范更新 ~/.webai-router/agents.json），通过 Web AI Router 的本地保存接口（/api/agents/save）把探测到的本地执行 Agent 注册进去并设为默认：
   - 若为本机 Hermes API Server：使用 hermes-api 驱动，api_key_source 设为 local（自动读取本机配置，切勿把任何明文 Key 写入回复或日志）；
   - 若为本机 DeepSeek Harness：使用 dsh 驱动；
   - 若为本机 CLI（Claude Code / Codex / Hermes CLI）：使用 cli 驱动并填入对应可执行命令模板；
   - 能力标签（capabilities）保持留空，方便我后续自行补充。
4. 真模型连通性验收：调用 Web AI Router 的测试连接接口（/api/agents/test）对已接入的执行 Agent 发起真实模型探活，确认模型返回正常与响应的模型 ID；若测试失败，直接输出具体失败原因（如未选模型、429 限流、额度不足或鉴权异常）并给出修复建议。
5. 输出简明结果：告诉我控制台访问地址、浏览器加载 extension/ 目录的绝对路径，以及已自动连通的执行 Agent 名称、驱动类型与测试结果（严禁在回复中输出任何明文密码、API Key 或 Token）。
```

### 方式 B：人工操作

#### 1. 环境要求与平台支持
- Python 3.9 及以上（仅使用标准库，无需安装第三方依赖）
- 任意 Chromium 内核浏览器（Chrome、Edge、Brave、Arc 等）
- **macOS**：开箱即用（含双击启动脚本、`launchd` 开机常驻以及 DeepSeek Harness ACP 驱动）
- **Linux / Windows**：支持命令行启动与 `hermes-api`、`cli`、`ssh`、`ws`、`file` 等通用执行驱动（开机常驻与 DSH 驱动暂仅限 macOS）

#### 2. 启动本地服务
- **macOS 双击启动**：双击项目根目录的 `一键启动.command`，自动在后台启动服务并打开控制台（默认端口 `18865`）。
- **命令行启动（全平台）**：
```bash
python3 router/router.py --port 18865
```
支持通过 `--port` 与 `--data-dir` 自定义端口和本地数据目录（默认 `~/.webai-router`）。

#### 3. 加载浏览器扩展
1. 打开浏览器的扩展管理页面，开启右上角 **「开发者模式」**。
2. 点击 **「加载已解压的扩展程序」**，选择本项目的 `extension/` 文件夹。
3. 打开并登录任意支持的网页 AI 平台，刷新标签页即可自动完成握手并接入控制台。

#### 4. 连接并测试执行 Agent
1. 点击控制台左下角 **「⚙️ 服务和 Agent 设置」**。
2. 编辑默认 Agent 或新增 Agent，选择驱动类型并按需填写地址、凭证、命令模板与能力标签。
3. 点击 **「🧪 测试连接」**，确认模型返回正常与模型 ID 显示无误后保存即可使用。

## 四、未实现的功能计划（Roadmap）

- [ ] **控制台多模态内容完整显示（已知限制，尚未解决）**：各网页 AI 平台输出的跨域沙盒交互图表（iframe）、原生生图及复杂组件卡片在控制台中的统一渲染问题尚未完全解决；目前遇到复杂多模态内容可点击消息右上角 **「↗ 原窗口」** 直接跳转原网页查看。
- [ ] **网页端 AI 作为标准 API 接入（计划中）**：计划支持将已接入的网页端 AI 池反向封装为本地标准 API（如 OpenAI 兼容接口），供第三方客户端、IDE 或自动化脚本直接调用。
- [ ] **独立桌面客户端（`client/`）**：将控制台封装为轻量原生桌面应用，支持系统托盘常驻、全局快捷键唤起与系统通知。
- [ ] **跨平台一键启动器**：补齐 Windows 与 Linux 桌面环境的开箱启动脚本与后台守护管理。
- [ ] **多会话工作区与检索导出**：支持按项目划分独立对话上下文、历史记录全文检索以及导出 Markdown。
- [ ] **更多 Agent 预设模板**：内置更多主流开源 Agent 驱动模板，进一步降低开箱接入成本。

## 五、隐私与安全设计

- **零 Cookie / Token 采集**：浏览器扩展仅监听页面自身的生成流与 DOM，绝不读取、转发或存储 Cookie、Session Token 或登录凭据；用于同账号多标签去重的账号指纹在扩展本地经 SHA-256 哈希后仅上报前 16 位匿名摘要。
- **仅绑定本机回环**：路由服务默认仅监听 `127.0.0.1`，切勿直接暴露到公网；跨机器连接建议仅在可信局域网或加密内网隧道中使用。
- **本地数据隔离**：`~/.webai-router/` 保存你的本机令牌、Agent 配置与历史对话，不在仓库目录内，切勿手动提交到公开仓库。
- **高危审批护栏**：涉及删除文件、修改生产配置或重启关键服务的高危操作，建议保持高危审批开启，人工确认后再放行。
- **系统代理与平台合规**：如开启全局代理，建议将 `127.0.0.1` / `localhost` 加入 `NO_PROXY`；请使用本人合法登录的网页会话并遵守各 AI 平台服务条款。

## 六、开发测试、目录结构与开源协议

在项目根目录运行全套单元测试与开源隐私红线检查：

```bash
python3 -m unittest discover -s router -p 'test_*.py' -v
```

```text
Web-AI-Router/
├── router/                   # 异步路由中心、SQLite 任务存储、多 Agent 驱动与独立 Web 控制台
├── extension/                # Manifest V3 浏览器扩展
├── agent/                    # 零依赖远端 WebSocket 执行端（wbr_agent.py）
├── agent-bridge-github/      # 原版 v1（Agent File Bridge）文档与蓝图归档
├── .github/workflows/        # GitHub Actions 自动测试与语法检查
├── AGENT_PROTOCOL.md         # 自定义执行端汇报格式与 file / ws 协议规范
├── 一键启动.command          # macOS 双击启动脚本
├── LICENSE                   # MIT 开源许可证
└── README.md                 # 项目说明文档
```

自定义执行端接入规范请参阅 [AGENT_PROTOCOL.md](AGENT_PROTOCOL.md)。本项目基于 [MIT License](LICENSE) 开源，欢迎通过 Issue 与 Pull Request 参与共建。
