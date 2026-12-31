# WeChat AI & PC Hub（个人微信直连自家电脑与云端全能助理）

**不用翻墙、打开个人微信就能直接对话的私有 AI 助手：远程控制家里 Windows 电脑、云端定时巡检、电脑文件一键传回微信、长期个人记忆、图片本地 OCR 识字，外加 0-Token 极速待办/记账/倒计时与 DeepSeek 92% 前缀缓存省钱架构。**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11+-3776AB.svg)](https://www.python.org/)
[![Platform: Windows + Ubuntu](https://img.shields.io/badge/Platform-Windows%20%2B%20Ubuntu-2ea44f.svg)](#)

---

## 核心解决什么痛点？

很多时候用国外 AI 客户端或开源 Agent 时常遇到三大痛点：
1. **移动端依赖外网环境**：出门在外必须挂代理，切来切去很麻烦；
2. **微信生态割裂**：找电脑上的一个 PDF / 截图，还是得走远程桌面或传输助手；
3. **Token 费用焦虑**：每次问服务器状态、记个待办、设个提醒都要烧 LLM 上下文，全套 Tool Schema 动辄一分钱一次对话。

本项目采用 **「个人微信（通过企业微信微信插件零距离直连） + 阿里云轻量网关 + Tailscale 内网穿透 + Windows 本机安全代理」** 架构，把所有常用日常能力都塞进微信同一个对话框里：

---

## 核心特性一览

### 1. 日常 0-Token 秒回通道（不花一分钱 API 费）
直接发口语或短指令，本地正则直通执行，**`<200ms` 秒回，0 Token 消耗**：
- **设备状态与快控**：`状态`、`电脑开着吗`、`日志`、`截屏` / `截屏 窗口名` / `窗口`、`锁屏`、`重启远控`、`别名`、`撤销修改`
- **异步后台任务**：`进度` / `后台任务`、`任务日志 TASK-XXX`、`停止任务 TASK-XXX`（编译/构建/测试后台跑，完成后自动推送微信）
- **Antigravity 强确认派活（先问后做）**：`确认派活 [AGY-XXX]`、`取消派活 [AGY-XXX]`、`Antigravity状态`（遇复杂工程任务仅生成待确认提案，绝不自动启动）
- **文件互传入盘**：转发 PDF / Word / TXT 文件给助理自动提取重点，发 `存到电脑` 落盘到 `D:\Inbox\`
- **倒计时提醒**：`10分钟后提醒我喝水`、`2小时后叫我开会`（自动生成一次性调度任务到点推送）
- **定时任务管理**：`任务`、`取消任务 JOB-XXX`
- **长期记忆本**：`记住 我常用 D:\Work`、`记忆`、`忘记 #1`
- **待办清单**：`添加待办 交水电费`、`待办`、`完成待办 1`
- **极简记账**：`花了 35 咖啡`、`记账 28 午饭`、`今日账单`、`本周账单`、`本月账单`（内置关键词自动分类餐饮/交通/数码/学习/日用/娱乐）
- **随手记**：`帮我随手记一下 今天修了某某Bug`（同步写个人知识库/Memos API）
- **180 天英语闭环（可选模块）**：`英语打卡`（70m）、`英语保底`（15m）、`英语进度`、`今日英语`、`英语复习`、`暂停英语` / `恢复英语`
- **主动思考与邮箱（0 Token 快捷）**：`邮件`、`关注雷达`、`暂停主动巡检` / `恢复主动巡检`

### 2. DeepSeek-V4.1-Flash（35 工具 + 92.8% 缓存）+ 按需 V4-Pro + 进度提示与流式段落直发
- 聊天对话、复杂指令、联网搜索（Tavily + Bing fallback，带防 SSRF 拦截）、读写整理电脑文件、实时桌面截屏与一键锁屏等默认走 **`deepseek-chat`（官方路由至 DeepSeek-V4.1-Flash 非思考档）** 调度 35 个压缩工具，兼顾响应速度与极低费用。
- 遇到高难逻辑、代码疑难排查或长文章精修时，只要消息以 **`深度 ...`** 或 **`pro ...`** 开头，网关自动把**该轮对话**切到 **`deepseek-v4-pro`** 深度思考模型，答完自动切回 Flash。
- **智能进度反馈 + 边写边发（方案 1A + 1B）**：
  - 短问题 2 秒内直接给出完整答复不刷屏；一旦遇到复杂推理（`>2.2s`）或调起联网搜索 / 电脑操作，自动发送精细进度提示（如 `🔍 正在联网检索资料…`、`💻 正在连接 Windows 电脑执行操作…`）。
  - 底层启用 DeepSeek SSE 流式拉取，按完整自然段（`>=180` 字换行且不在代码块围栏内部）边写边发，减少干等延迟。
- **微信原生友好排版**：`wechat_notifier` 内置 Markdown 转手机排版引擎，自动将 `###`/`**`/代码块转为 `▌ 标题`、`「重点」` 和框线代码块。
- **静态 System Prompt + 尾部注入长期记忆与时间**，实测第 2 轮对话**前缀缓存命中率约 92.8%~93.8%**（缓存命中输入低至 `0.02~0.04 元/百万 Token`）。

### 3. 五大高阶助理能力
1. **自然语言定时任务引擎**：支持 `once`（倒计时/定点）、`daily`（如"每天早上9点半自动发我睡眠/天气总结"）、`weekly`（工作日定时提醒），支持 0-Token 提醒/巡检 与 AI 复杂汇总三种动作类型。
2. **双向文件互传 + 实时看屏锁屏**：说 *"把电脑 D:\workfiles\report.pdf 发我"* 可将 `<=20 MB` 原图/附件直传微信；在微信转发 PDF / Word / TXT 给助理会自动提炼重点并支持回复 `存到电脑` 落盘 `D:\Inbox\`；发 `截屏` / `锁屏` 一键看桌面或锁定 Windows。
3. **长期个人记忆本**：SQLite 持久化保存偏好、常用目录、个人习惯（上限 30 条紧凑摘要），跨天清除了短时聊天窗口后依然记得你的习惯。
4. **微信发图原生识图 & 语音条直聊**：默认复用 `DEEPSEEK_API_KEY`（`DeepSeek-V4.1-Flash` 原生视觉）看懂截图与照片并配 `tesseract-ocr` 离线兜底；配置 `ASR_API_KEY`（默认兼容硅基流动免费 `FunAudioLLM/SenseVoiceSmall`）后，内置 `ffmpeg` 自动将微信 `.amr` 语音转成 16kHz WAV 识字并自动清理句末标点，直接按住说话就能触发 0-Token 或 AI 执行。
5. **7×24 小时后台主动巡检守护**：每 30 分钟后台静默检测各守护进程存活状态、服务器磁盘剩余空间（>=88% 告警）与可用内存（<120MB 告警），同类型异常自带 6 小时冷却节流，不刷屏只保平安。

6. **异步后台长任务与 Antigravity 强确认派活**：耗时命令通过 `POST /api/v1/tasks/start` 异步执行并落盘日志（完成后自动推微信，支持实时查日志与终止子进程树）；遇到复杂多文件开发/重构时，网关与本机代理强制实行「提案（`AGY-XXX`）→ 代码级防同轮自批 → 用户明确确认 → 启动官方 `agy -p` 无头模式执行并汇报」的二段确认闭环。

### 4. 三级防线保护自家电脑（L1 / L2 / L3 + 回滚快照）
- **L1 绿灯**：工作盘（D/E 盘）完整文件增删改查、运行测试脚本免验证；所有覆写/Patch 前自动生成快照备份（支持按 `backup_id` 一键回滚），软删除移入 `_MuseTrash`。
- **L2 黄灯（TOTP 硬件动态码）**：写/改/删 `C:\` 系统盘、读取 `.ssh`/`.env`/`.pem`/浏览器凭据、执行 `reg`/`sc`/`netsh`/`Stop-Process` 等高危命令时，**服务端物理拦截并返回 HTTP 202**，必须看一眼手机 Authenticator 的 **6 位动态验证码** 回复确认后才执行。
- **L3 红灯**：`format`/`diskpart`、`System32` 写入、窃密工具及代理自身源码/`.env`/`audit.db` 永久封禁。

---

## 目录结构

```text
wechat-ai-pc-hub/
├── pc-agent/                        # 运行在 Windows 电脑端的本地执行代理 (:8765)
│   ├── app.py                       # FastAPI 路由 + 截屏/锁屏/收件箱/下载与 TOTP 审批
│   ├── policy.py                    # 三层权限引擎 (L1 / L2 / L3)
│   ├── storage.py                   # SQLite 审计日志 + 自动快照备份 + 软删除回收站
│   ├── run_server.py                # 兼容 pythonw.exe 的后台静默守护入口
│   ├── install-windows.ps1          # Windows 一键部署（venv + 密钥 + TOTP 二维码 + 开机自启）
│   ├── .env.example
│   ├── requirements.txt
│   └── tests/test_policy_and_api.py # 完整策略、截屏、锁屏与回滚单测 (8 passed)
├── gateway/                         # 运行在阿里云 Ubuntu 服务器的公网网关 (:8003)
│   ├── app.py                       # FastAPI 网关入口 + 企微回调 + 截屏/文件双向转发
│   ├── wecom_bot.py                 # 0-Token 指令引擎 + DeepSeek 35 工具 + OCR/视觉 + 守护协程
│   ├── file_parser.py               # PDF / Word(.docx) / TXT 正文解析与 24h 收件箱缓存
│   ├── hub_store.py                 # 定时任务 / 长期记忆 / 待办 / 记账 / 告警节流 SQLite 存储
│   ├── english_coach.py             # 180 天英语三步闭环教练（每日推送 / 艾宾浩斯复习 / 不断链打卡）
│   ├── proactive_brain.py           # 自主心跳思考器 + Gmail 推送接收 + 睡眠到达复盘 + 关注雷达
│   ├── gmail_apps_script_bridge.gs  # 零密码 Google Apps Script Gmail 只读推送桥模板
│   ├── web_tools.py                 # 联网搜索 (Tavily / Bing) + 防 SSRF 网页正文提取
│   ├── wechat_notifier.py           # 企业微信手机排版美化 + UTF-8 分段推送 + 素材收发
│   ├── install-ubuntu.sh            # Ubuntu 一键部署脚本
│   ├── systemd/muse-pc-gateway.service.example
│   ├── .env.example
│   └── requirements.txt
└── docs/
    └── architecture-and-security.md # 全链路架构、92% 缓存原理与 2C2G 避坑指南
```

---

## 四步零基础部署指南

### 第一步：建立电脑与云服务器的 Tailscale 加密内网
1. 在 Windows 电脑和阿里云 Ubuntu 服务器分别安装 [Tailscale](https://tailscale.com/download) 并登录同一账号。
2. 分别执行 `tailscale ip -4` 记录下 **电脑端 IP**（如 `100.64.0.10`）和 **服务器 IP**（如 `100.64.0.2`）。
> 如遇企业内网/校园网 P2P 打洞困难，可顺便用另一套轻量自建方案搭建私有 DERP 中转节点。

### 第二步：在 Windows 电脑部署 `pc-agent`
1. 克隆仓库并进入 `pc-agent` 目录，以管理员身份运行 PowerShell：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install-windows.ps1 -ServerTailscaleIp "100.64.0.2"
   ```
2. 脚本会自动创建虚拟环境、生成随机通信密钥 `AGENT_SECRET` 与 `totp_setup_qr.png`，并注册开机无窗口自启任务。
3. 打开手机 Microsoft Authenticator 或 Google Authenticator 扫描 `totp_setup_qr.png` 绑定 6 位动态码，同时记下 `.env` 中的 `AGENT_SECRET`。
4. 运行单元测试确认策略引擎工作正常：
   ```powershell
   .\.venv\Scripts\pytest.exe tests\test_policy_and_api.py -v
   ```

### 第三步：在阿里云 Ubuntu 部署 `gateway`
1. 上传 `gateway/` 目录到服务器，执行一键安装脚本：
   ```bash
   sudo bash install-ubuntu.sh
   ```
2. 编辑 `/etc/muse-pc-gateway/.env`，填入：
   - `PC_AGENT_BASE_URL=http://<你的电脑Tailscale IP>:8765`
   - `PC_AGENT_SECRET=<刚才电脑生成的 AGENT_SECRET>`
   - `DEEPSEEK_API_KEY=sk-...`
   - `TAVILY_API_KEY=tvly-...`（可选，每月 1000 次免费联网搜索）
   - 企业微信 `WECOM_CORP_ID`、`WECOM_AGENT_ID`、`WECOM_AGENT_SECRET`、`WECOM_CALLBACK_TOKEN`、`WECOM_ENCODING_AES_KEY`
3. 在 Nginx 80 端口（或已配置证书的域名站点）转发企业微信回调：
   ```nginx
   location = /wecom/callback {
       proxy_pass http://127.0.0.1:8003/wecom/callback;
       proxy_set_header Host $host;
       proxy_set_header X-Real-IP $remote_addr;
   }
   ```
4. 重启网关：`sudo systemctl restart muse-pc-gateway`

### 第四步：接入个人微信（企微自建应用 + 微信插件）
1. 注册一个个人免费企业微信，新建自建应用，记下 `CorpID`、`AgentId`、`Secret`。
2. 在应用后台 **接收消息 -> 设置 API 接收** 中填写 URL（如 `http://<公网IP>/wecom/callback`）、随机生成的 `Token` 和 `EncodingAESKey` 并保存（注意先填 `.env` 重启网关再点保存校验）。
3. 在企业微信后台 **我的企业 -> 微信插件** 中用**个人微信扫码关注**。之后在普通微信聊天列表里就能直接收发消息、发图 OCR 和收发电脑文件了！

### 第五步：180 天英语闭环教练（开箱即用，支持暂停/调时）
- `gateway/english_coach.py` 内置三阶段 180 天英语学习闭环：
  - **13:30 艾宾浩斯复习卡**：按 `1 / 3 / 7 / 15 / 30` 天间隔抓取个人知识库 `#英语` 随手记，每日抽检至多 3 条（无记录时自动给热身开场句）。
  - **18:30 每日主题语料卡**：周一至周日按「科技 AI / 生活喜剧 / 商业职场 / 旅行美食 / 动漫影视 / 自由畅玩 / 周复盘」自动匹配 Stage 1–3 难度，联网检索 1 篇真实英文链接、配看剧跟读法、4 个口语词组、2 个口语对练讨论题及 15 分钟保底方案。
  - **23:00 不断链保底提醒**：仅当天尚未打卡时推送提醒；支持发 `英语打卡`（70m）、`英语保底`（15m）、`英语进度`、`今日英语`、`英语复习`、`暂停英语` / `恢复英语` 等 0-Token 快捷指令，也支持自然语言通过 `manage_english_study` 工具修改推送时间或记录自定义时长。

### 第六步：自主心跳思考器 + 零密码 Gmail 推送桥（可选）
- `gateway/proactive_brain.py` 所有个人画像与关注雷达项均持久化存储在 SQLite，**源码零硬编码隐私**：
  - **自主心跳思考**：默认每天 `10:30 / 15:30 / 21:00` 按类别分流检查关注雷达网页更新、待处理邮件与未完成待办；采用「宁缺毋滥」静默门控，无高价值新进展时保持静默不打扰。
  - **身体与健康传感器雷达（`category=health`）**：无需联网搜索，直接读取本地健康同步服务的近 7 天睡眠明细、运动记录（`exercise`）、步数消耗、心率血氧与体重体脂变化，结合个人画像基线（如体成分与目标）给出趋势提醒与可执行建议。
  - **睡眠到达感知复盘**：`06:00–22:00` 后台每 5 分钟静默检测一次原始睡眠记录，结合按小时切分的**醒后步数（`steps_after_wake`，自动剔除凌晨睡前步数）+ 90 分钟稳定期**防回笼觉误推；若手表后续合并回笼觉新增 `>= 40` 分钟，自动追发一次合并更新。
  - **零密码 Gmail 推送桥**：在网关 `.env` 配置 `MAIL_BRIDGE_SECRET`，将 `gateway/gmail_apps_script_bridge.gs` 填入 `script.google.com` 并运行 `setupTrigger15Min`，即可每 15 分钟只读推送收件箱新邮件摘要到 `/api/v1/mail/ingest`，高优先级邮件立即微信提醒，也可直接发 `邮件` 或自然语言检索。

---

## 免责声明与安全建议

- **请勿对公网直接开放 8765 端口**，`pc-agent` 仅应通过 Tailscale 内网被云端网关访问，且务必保留 `ALLOWED_CLIENT_IPS` 白名单。
- 如使用个人敏感数据目录或财务脚本，请妥善保管 `.env` 与手机 TOTP 验证器，切勿将真实密钥提交到代码仓库。
