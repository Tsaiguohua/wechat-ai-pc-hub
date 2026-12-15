# 架构原理与安全模型深度说明

## 1. 全链路数据流架构

```text
个人微信 (企微微信插件单窗口全能直连)
    ↕ HTTPS (WXBizMsgCrypt AES-256-CBC 加解密 + 微信排版美化)
阿里云网关 (:8003 FastAPI + DeepSeek-V4.1-Flash/Pro + 32工具 + PDF/Word解析 + Vision/OCR)
Tailscale WireGuard 点对点加密隧道 (100.64.x.x:8765)
    ↕ IP 白名单 + X-Agent-Secret 鉴权 + L1/L2/L3 策略引擎
Windows 电脑本地代理 (MusePcAgent, pythonw.exe 静默守护)
```

---

## 2. 三层权限隔离模型（L1 / L2 / L3）

所有涉及本地磁盘读写的接口（`files/list`、`files/read`、`files/download_raw`、`files/upload_inbox`、`files/write`、`files/patch`、`files/move`、`files/copy`、`files/delete`、`commands/run`）全部由 `pc-agent/policy.py` 在执行前强制判定：

| 安全等级 | 响应状态码 | 触发范围 | 处理机制 |
| :--- | :--- | :--- | :--- |
| **L1 绿灯直通** | HTTP 200 | 工作盘（如 `D:\`、`E:\`）完整读写改移动软删；`C:\` 普通目录只读 | 直接执行；修改与覆盖前自动留存文件快照（`BAK-*`），删除移入 `_MuseTrash` |
| **L2 黄灯硬件审批** | HTTP 202 (`approval_required`) | 任何向 `C:\` 写入/修改/删除；读取 `.ssh` / `.env` / `.pem` / `.key` / 浏览器密码库；高危命令（`reg`、`sc`、`netsh`、`Stop-Process` 等） | 暂停执行生成 `REQ-*` 待审批单（180s 过期），AI 向微信索要手机 Authenticator 6 位 TOTP 动态码后才放行（支持防重放 HTTP 409） |
| **L3 红灯永久禁区** | HTTP 403 | `format`、`diskpart`、`bcdedit`、`lsass`、修改 `C:\Windows\System32` 等系统目录、远程读/改代理自身源码与 `.env`/`audit.db` | 永久拒绝，即使输入验证码也不放行 |

---

## 3. DeepSeek 前缀缓存优化与 0-Token 通道

1. **0-Token 极速快捷通道（`wecom_bot._try_fast_command`）**
   - 直接本地正则匹配日常高频指令：**状态 / 睡眠 / 健康 / 日志 / 截屏 / 锁屏 / 存到电脑 / 10分钟后提醒我xxx / 任务 / 取消任务 / 记住 xxx / 记忆 / 待办 / 添加待办 / 完成待办 / 花了 35 咖啡 / 本月账单 / 随手记 xxx**。
   - **消耗 `0` API Token**，响应延迟 `< 200ms`。
2. **DeepSeek-V4.1-Flash 92.8% 前缀缓存命中与按需 Pro 切换**
   - 日常对话默认配置 `DEEPSEEK_MODEL=deepseek-chat`（路由至 `DeepSeek-V4.1-Flash` 非思考档，避免无谓的思考推理 Token 开销）；支持通过消息前缀 `深度 ...` / `pro ...` 单次按需切入 `deepseek-v4-pro`。
   - `SYSTEM_PROMPT` 与 32 个压缩版 `TOOLS_SCHEMA` 全程保持 **100% 静态不变**，当前北京时间与 `[长期记忆: ...]`（上限 450 字符）统一追加到最新一条 `user` 消息尾部。
   - 配合 30 分钟、最多 6 条短时对话滑动窗口，实测第 2 轮即可命中 3,072 / 3,312 Token（**约 92.8% 前缀缓存命中率**，享缓存命中约 98% 折扣，闲时低至 0.02 元/百万 Token）。
   - **原生视觉复用**：开启 `VISION_REUSE_DEEPSEEK=true`（默认）时，发图直接复用 `DEEPSEEK_API_KEY` 调起 `DeepSeek-V4.1-Flash` 视觉理解，并在接口异常或未启用时自动回退到本地 `tesseract-ocr`。
   - **SSE 流式按段推送与智能状态提示**：`wecom_bot` 启用 `stream=True` 实时接收增量内容，在超过 2.2 秒或触发工具调用时自动推送状态提示（`⏳` / `🔍` / `💻`），并在非代码块围栏内部按完整自然段节流（`>=1.5s`）边写边发。

---

## 4. 阿里云轻量服务器（2C2G）常见坑位排查

- **Tailscale 与阿里云内网源（100.100.x.x）冲突**：
  Tailscale 启用了 `100.64.0.0/10` 路由/规则后，阿里云内网 DNS（`100.100.2.136/138`）及内网镜像源（`100.100.2.148`）可能被拦截导致超时。
  - 解决方案：`/etc/systemd/resolved.conf.d/` 配置公共 DNS（如 `223.5.5.5`、`119.29.29.29`），`apt` 使用公网镜像源（如 `mirrors.aliyun.com` / `mirrors.tuna.tsinghua.edu.cn`）。
- **轻量内存控制**：
  - Python 虚拟环境加 `--system-site-packages` 复用 `apt` 安装的 `python3-cryptography`，避免 2G 内存主机在 `pip install cryptography` 时编译 Rust 导致 OOM。
  - `tesseract-ocr` 仅按次通过 `asyncio.create_subprocess_exec` 唤起子进程处理单张图片，平时 **0 常驻内存**，配合 systemd `MemoryMax=384M` 上限可稳定长期运行。
