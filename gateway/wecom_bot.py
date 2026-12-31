"""企业微信双向机器人引擎：零费用快捷指令 + DeepSeek 自然语言 AI 全能助手（高缓存命中低成本版）。"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import sqlite3
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from fastapi import HTTPException

import file_parser
import english_coach
import hub_store
import proactive_brain
from web_tools import fetch_webpage, web_search
from wechat_notifier import download_wecom_media, send_wechat_file, send_wechat_notification

logger = logging.getLogger("wecom_bot")

DEFAULT_DB_PATH = "/var/lib/muse-pc-gateway/wecom_bot.db"
MEDIA_TMP_DIR = Path(os.getenv("WECOM_MEDIA_TMP_DIR", "/var/lib/muse-pc-gateway/media"))
_CURRENT_USER_ID: contextvars.ContextVar[str] = contextvars.ContextVar("_CURRENT_USER_ID", default="")
_PROPOSED_DISPATCHES_THIS_TURN: contextvars.ContextVar[set[str] | None] = contextvars.ContextVar(
    "_PROPOSED_DISPATCHES_THIS_TURN", default=None
)


def _get_active_user() -> str:
    return (_CURRENT_USER_ID.get() or os.getenv("WECOM_TO_USER", "").strip() or "@all").strip()


HELP_TEXT = """【0费用秒回（不花余额）】
- 状态 / 睡眠 / 健康 / 日志
- 截屏 / 截屏 窗口名 / 窗口 / 锁屏 / 重启远控（全屏或指定窗口高清截屏、自救重启）
- 别名 / 撤销修改（常用目录别名本、一句话回滚上次电脑文件改动）
- 进度 / 后台任务 / 任务日志 TASK-XXX / 停止任务 TASK-XXX
- 确认派活 [AGY-XXX] / 取消派活 [AGY-XXX] / Antigravity状态（先确认再派活）
- 存到电脑（把刚发给助理的微信文件存入 D:\\Inbox）
- 帮助 / 重置对话（清空多轮上下文，保留长期记忆）
- 帮我随手记一下 内容（直接上站且与Muse互通）
- 10分钟后提醒我喝水 / 任务 / 取消任务 JOB-XXX
- 记住 我习惯用vscode / 记忆 / 忘记 #1
- 待办 / 添加待办 交水电费 / 完成待办 1
- 花了 35 咖啡 / 记账 28 午饭 / 本月账单 / 今日账单

【180 天英语闭环（0 Token 快捷）】
- 英语打卡 / 英语保底 / 英语进度 / 今日英语 / 英语复习 / 暂停英语 / 恢复英语

【主动思考与邮箱（0 Token 快捷）】
- 邮件 / 关注雷达 / 暂停主动巡检 / 恢复主动巡检

【自然语言直聊（DeepSeek V4.1-Flash + 35 工具）】
- "每天早上9点半自动发我昨晚睡眠总结"
- "帮我把电脑 D:\\workfiles\\report.pdf 发到微信"
- "截个屏看看我电脑当前弹窗报什么错"
- "深度 帮我分析下这段代码漏洞"（单次切 V4-Pro 深度思考）
- 直接发语音条 / 图片或转发 PDF/Word/TXT：自动转文字、识图或存入电脑
（改 C盘/读密钥/高危命令会自动拦截索要 6位动态码）"""

# 静态不变的系统提示词（确保命中 DeepSeek 前缀缓存，切勿拼入动态时间或用户记忆）
SYSTEM_PROMPT = """你是用户的私人电脑、阿里云、博客知识库、日程事务与全球联网 AI 助理，通过个人微信回复。

可用工具：
1. web_search / fetch_webpage：搜国内外新闻与技术资料、读取公开网页正文（新闻设 topic='news'，回复简附来源）。
2. get_server_and_pc_status / get_health_summary：查阿里云/电脑状态及三星健康睡眠步数。
3. create_memo / list_memos / archive_memos / list_blog_articles / publish_blog_article：随手记与博客发布（与 /memos/ 及 Muse 互通）。
   - 严格区分入口：用户说“随手记 / 记一下 / 放到随手记 / 存随手记”时，**只允许调用 `create_memo`**（默认必须 `visibility='public'`，仅明确说私密时才用 `private`），**严禁擅自调用 `publish_blog_article`**！
   - 只有用户明确说“整理成文章 / 写篇文章 / 发布到文章 / 发到技术文章”时，才调用 `publish_blog_article`（未说直接上线时 `mode='draft'`）。
   - 正文排版与标签规范：
     - **随手记 (`create_memo`)**：必须自动提炼 2~5 个精准标签，既写在首行标题后（例如 `矩阵乘法与 Peak Performance 笔记 #矩阵乘法 #性能优化 #C++ #Cache`），又以不带 `#` 的数组传入 `tags` 参数（`tags` 必填）；正文对齐随手记卡片风格，**不要使用 `#` / `##` / `###` 标题语法**，改用首行标题 + `**1. 小节名**` + `- ` 列表 + `>` 重点引用 + 表格 + 带语言标签的代码块（如 ```cpp / ```python / ```bash）。
     - **技术文章 (`publish_blog_article`)**：使用与知识库一致的完整 Markdown（可使用 `##`/`###` 目录标题、`**加粗**`、`- ` 列表、`>` 重点引用、表格、带语言标签的代码块）。
4. search_knowledge_base / read_kb_page：查 6 套专业知识库和文章。
5. pc_* 工具：操作 Windows 文件、跑 D盘测试、查看日志（所有路径/cwd 均支持路径别名如 博客/下载/桌面/收件箱/工作目录/微信助手/健康SDK）；pc_send_file_to_wechat 将电脑文件发回手机（<=20MB 发微信，>20MB 自动走 Taildrop 直传手机）；pc_screenshot_to_wechat 支持全屏或按 window_query 指定窗口高清截屏并看图解错；pc_list_windows 列出当前可见窗口；pc_manage_aliases 维护常用目录别名本；pc_undo_last_edit 一句话撤销上次电脑修改（无需记 backup_id）；pc_lock_screen 一键锁屏；pc_restart_tailremote 重启 TailRemote 远控服务自救；pc_save_recent_wechat_file 将微信收到的最近文件存入电脑。
   - 后台长任务：耗时较长的编译、构建、测试或批处理脚本，优先调 `pc_start_background_task` 后台异步执行（立刻返回 TASK-XXX，跑完会自动微信汇报；用户可发「进度」「任务日志 TASK-XXX」「停止任务 TASK-XXX」查看或终止）。
   - **Antigravity 派活铁律（只派 Antigravity，不用 Codex，必须先问用户确认）**：
     - 简单查询、状态检查、单文件小改、日常短命令由你自己直接完成，**不要什么任务都推给 Antigravity**。
     - 当任务涉及多文件编程开发、复杂重构/排错或用户要求交给 AI 开发时，**严禁直接启动**！必须先调用 `pc_propose_antigravity_task` 生成待确认单（`AGY-XXX`），然后向用户清楚列出**工作目录与准备做的事**，并明确提问：*“是否需要交给电脑上的 Antigravity 来操作实现？确认请回复「确认派活 AGY-XXX」（或直接说确认交给Antigravity），不用请回复「取消派活」。”*
     - **只有在用户发下一条消息明确同意后**，才允许调用 `pc_confirm_antigravity_task(dispatch_id=..., user_confirmed=True)` 启动执行！
6. manage_schedule：设置/查看/停用/删除定时提醒、定时巡检或定时 AI 任务（once/daily/weekly；纯提醒用 reminder，查状态或睡眠用 fast_cmd，需搜索汇总用 ai_prompt）。
7. manage_memory / manage_todo / manage_expense：长期个人记忆本、待办清单与消费记账汇总。

规则：
- 微信聊天回复本身保持精简纯文本中文，适合手机阅读；但写入随手记和文章的正文参数请使用与知识库一致的规范 Markdown 排版。
- 实事求是：必须先调工具再作答；用户说"记住..."、"以后注意..."时调 manage_memory 存入长期记忆。
- 电脑返回 status='approval_required' (202) 时暂停并展示 request_id、summary、reason，索要手机 Authenticator 6位验证码后再调 pc_confirm_approval；返回 403 则告知不可执行。"""

# -------------------- 精简版 29 工具 Schema（极致压缩 Token + 稳定前缀缓存） --------------------

TOOLS_SCHEMA: list[dict[str, Any]] = [
    {"type": "function", "function": {"name": "get_server_and_pc_status", "description": "查阿里云服务与电脑CPU/内存/GPU/磁盘", "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {"name": "get_health_summary", "description": "查最近N天三星健康睡眠/步数/心率/血氧", "parameters": {"type": "object", "properties": {"days": {"type": "integer", "minimum": 1, "maximum": 14, "default": 2}}, "required": []}}},
    {"type": "function", "function": {"name": "create_memo", "description": "保存随手记到网站/memos/。用户说随手记/记一下/放到随手记时只调此工具，严禁擅自发成文章；默认public才能在网页看到，仅明确要求私密时用private；必须自动提炼2~5个标签同时放在首行末尾(#标签)和tags数组里；正文不要使用##/###标题语法，改用首行标题+**小节名**+>引用+表格+带语言标签代码块", "parameters": {"type": "object", "properties": {"content": {"type": "string", "description": "随手记正文：首行写标题并附 #标签；禁用 #/##/### 标题语法，小节用 **1. xxx**，重点用 > 引用，代码用带语言标签的代码块"}, "tags": {"type": "array", "items": {"type": "string"}, "description": "自动提炼2~5个精准标签（不带#）"}, "visibility": {"type": "string", "enum": ["public", "private"], "default": "public"}}, "required": ["content", "tags"]}}},
    {"type": "function", "function": {"name": "list_memos", "description": "查随手记列表", "parameters": {"type": "object", "properties": {"status": {"type": "string", "enum": ["inbox", "archived", "all"], "default": "inbox"}, "days": {"type": "integer", "minimum": 1, "maximum": 365}, "q": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 15}}, "required": []}}},
    {"type": "function", "function": {"name": "archive_memos", "description": "批量归档随手记并关联文章slug", "parameters": {"type": "object", "properties": {"memo_ids": {"type": "array", "items": {"type": "integer"}}, "linked_article_slug": {"type": "string"}}, "required": ["memo_ids"]}}},
    {"type": "function", "function": {"name": "list_blog_articles", "description": "列博客已发布文章与草稿", "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {"name": "publish_blog_article", "description": "仅当用户明确说“整理成文章/写篇文章/发布到文章/发到技术文章”时调用，保存草稿(draft)或上线发布(publish)到/notes/；随手记请求严禁调此工具；正文使用与知识库一致的规范Markdown排版", "parameters": {"type": "object", "properties": {"title": {"type": "string"}, "content_markdown": {"type": "string", "description": "规范Markdown正文(##/###、**加粗**、>引用、表格、带语言标签代码块)"}, "topic": {"type": "string", "enum": ["embedded", "linux", "cpp", "edge-ai"], "default": "linux"}, "description": {"type": "string", "default": ""}, "slug": {"type": "string"}, "mode": {"type": "string", "enum": ["publish", "draft"], "default": "draft"}, "archive_memo_ids": {"type": "array", "items": {"type": "integer"}, "default": []}}, "required": ["title", "content_markdown"]}}},
    {"type": "function", "function": {"name": "search_knowledge_base", "description": "全文检索博客5套知识库与文章", "parameters": {"type": "object", "properties": {"q": {"type": "string"}, "library": {"type": "string", "enum": ["embedded", "interview", "edge-ai", "cpp-book", "c-oop-embedded", "articles"]}, "limit": {"type": "integer", "minimum": 1, "maximum": 15, "default": 6}}, "required": ["q"]}}},
    {"type": "function", "function": {"name": "read_kb_page", "description": "按字符串page_id读取知识库正文(支持offset翻页)", "parameters": {"type": "object", "properties": {"page_id": {"type": "string", "description": "搜索返回的完整page_id字符串"}, "offset": {"type": "integer", "minimum": 0, "default": 0}}, "required": ["page_id"]}}},
    {"type": "function", "function": {"name": "web_search", "description": "全球联网搜索中英文新闻/技术/金融资讯", "parameters": {"type": "object", "properties": {"query": {"type": "string", "description": "海外资讯用英文关键词更佳"}, "max_results": {"type": "integer", "minimum": 1, "maximum": 8, "default": 4}, "topic": {"type": "string", "enum": ["general", "news", "finance"], "default": "general"}, "days": {"type": "integer", "minimum": 1, "maximum": 30}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "fetch_webpage", "description": "提取公开/海外网页正文", "parameters": {"type": "object", "properties": {"url": {"type": "string"}, "max_chars": {"type": "integer", "minimum": 500, "maximum": 15000, "default": 6000}}, "required": ["url"]}}},
    {"type": "function", "function": {"name": "pc_list_files", "description": "列电脑目录内容", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "recursive": {"type": "boolean", "default": False}, "max_entries": {"type": "integer", "default": 100}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "pc_search_files", "description": "搜电脑文件名或内容", "parameters": {"type": "object", "properties": {"root_path": {"type": "string"}, "name_pattern": {"type": "string"}, "content_keyword": {"type": "string"}, "max_results": {"type": "integer", "default": 30}}, "required": ["root_path"]}}},
    {"type": "function", "function": {"name": "pc_read_file", "description": "读电脑文件", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "start_line": {"type": "integer", "default": 1}, "end_line": {"type": "integer"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "pc_write_file", "description": "写入电脑文件(覆盖前自动备份)", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}}},
    {"type": "function", "function": {"name": "pc_patch_file", "description": "局部替换修改电脑代码/文本(自动备份)", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "target": {"type": "string"}, "replacement": {"type": "string"}, "replace_all": {"type": "boolean", "default": False}}, "required": ["path", "target", "replacement"]}}},
    {"type": "function", "function": {"name": "pc_mkdir", "description": "新建电脑文件夹", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "pc_move_file", "description": "移动或重命名电脑文件/目录", "parameters": {"type": "object", "properties": {"src": {"type": "string"}, "dst": {"type": "string"}, "overwrite": {"type": "boolean", "default": False}}, "required": ["src", "dst"]}}},
    {"type": "function", "function": {"name": "pc_copy_file", "description": "复制备份电脑文件/目录", "parameters": {"type": "object", "properties": {"src": {"type": "string"}, "dst": {"type": "string"}, "overwrite": {"type": "boolean", "default": False}}, "required": ["src", "dst"]}}},
    {"type": "function", "function": {"name": "pc_delete_file", "description": "软删除电脑文件至回收区", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "pc_restore_backup", "description": "按backup_id还原电脑文件", "parameters": {"type": "object", "properties": {"backup_id": {"type": "string"}}, "required": ["backup_id"]}}},
    {"type": "function", "function": {"name": "pc_run_command", "description": "在电脑执行命令并记日志", "parameters": {"type": "object", "properties": {"command": {"type": "string"}, "cwd": {"type": "string"}, "shell": {"type": "string", "enum": ["powershell", "cmd"], "default": "powershell"}, "timeout_seconds": {"type": "integer", "default": 60}}, "required": ["command", "cwd"]}}},
    {"type": "function", "function": {"name": "pc_audit_recent", "description": "查电脑最近操作与测试日志", "parameters": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 15}}, "required": []}}},
    {"type": "function", "function": {"name": "pc_confirm_approval", "description": "用6位TOTP动态码放行L2审批单", "parameters": {"type": "object", "properties": {"request_id": {"type": "string"}, "totp_code": {"type": "string"}}, "required": ["request_id", "totp_code"]}}},
    {"type": "function", "function": {"name": "pc_send_file_to_wechat", "description": "提取电脑文件发回手机(支持路径别名如 下载/foo.pdf；<=20MB直发微信，>20MB自动走Taildrop直传手机)", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "auto_taildrop": {"type": "boolean", "default": True}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "pc_screenshot_to_wechat", "description": "截取电脑全屏或指定窗口发到微信(可附带视觉看图分析)", "parameters": {"type": "object", "properties": {"all_screens": {"type": "boolean", "default": False}, "window_query": {"type": "string", "description": "可选：只截指定窗口如 VS Code、Chrome、Keil、微信"}, "analyze": {"type": "boolean", "default": False}}, "required": []}}},
    {"type": "function", "function": {"name": "pc_list_windows", "description": "列出电脑当前可见窗口标题与进程名", "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {"name": "pc_manage_aliases", "description": "查看/添加/删除常用目录路径别名本", "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": ["list", "set", "delete"]}, "alias": {"type": "string"}, "path": {"type": "string"}}, "required": ["action"]}}},
    {"type": "function", "function": {"name": "pc_undo_last_edit", "description": "一键撤销最近一次电脑文件修改(自动取最新backup_id回滚)", "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {"name": "pc_lock_screen", "description": "立即锁定Windows电脑屏幕", "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {"name": "pc_restart_tailremote", "description": "重启Windows电脑上的TailRemote远控服务并检查7443端口监听(远控卡死时自救)", "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {"name": "pc_save_recent_wechat_file", "description": "把用户最近发给微信的文件保存到电脑D:\\Inbox", "parameters": {"type": "object", "properties": {"target_dir": {"type": "string", "default": "D:\\Inbox"}, "custom_filename": {"type": "string", "default": ""}}, "required": []}}},
    {"type": "function", "function": {"name": "pc_start_background_task", "description": "在电脑后台异步启动耗时命令(编译/构建/测试/脚本)，立刻返回TASK-ID，完成后自动推送微信通知", "parameters": {"type": "object", "properties": {"command": {"type": "string"}, "cwd": {"type": "string"}, "title": {"type": "string"}, "shell": {"type": "string", "enum": ["powershell", "cmd"], "default": "powershell"}, "timeout_seconds": {"type": "integer", "default": 1800}, "notify_wechat": {"type": "boolean", "default": True}}, "required": ["command", "cwd"]}}},
    {"type": "function", "function": {"name": "pc_list_background_tasks", "description": "查看电脑后台运行中与最近完成的任务列表", "parameters": {"type": "object", "properties": {"limit": {"type": "integer", "default": 15}}, "required": []}}},
    {"type": "function", "function": {"name": "pc_get_task_log", "description": "查看指定后台任务(TASK-XXX)状态与末尾日志", "parameters": {"type": "object", "properties": {"task_id": {"type": "string"}, "tail_lines": {"type": "integer", "default": 35}}, "required": ["task_id"]}}},
    {"type": "function", "function": {"name": "pc_stop_background_task", "description": "停止指定运行中的后台任务及其子进程", "parameters": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}}},
    {"type": "function", "function": {"name": "pc_propose_antigravity_task", "description": "【仅生成提案，绝不启动执行】为复杂多文件开发/重构任务创建待用户确认的 Antigravity 派活单(AGY-XXX)，创建后必须询问用户是否确认交给电脑上的 Antigravity 实现", "parameters": {"type": "object", "properties": {"title": {"type": "string"}, "cwd": {"type": "string"}, "prompt": {"type": "string"}, "model": {"type": "string", "default": ""}, "effort": {"type": "string", "default": ""}, "reason": {"type": "string", "default": ""}}, "required": ["title", "cwd", "prompt"]}}},
    {"type": "function", "function": {"name": "pc_confirm_antigravity_task", "description": "【仅限用户在后续消息明确同意后调用】确认并启动指定(或最新)待确认的 Antigravity 派活单；禁止在刚生成提案的同一轮内调用", "parameters": {"type": "object", "properties": {"dispatch_id": {"type": "string", "default": ""}, "user_confirmed": {"type": "boolean"}}, "required": ["user_confirmed"]}}},
    {"type": "function", "function": {"name": "pc_cancel_antigravity_task", "description": "取消待确认的 Antigravity 派活单", "parameters": {"type": "object", "properties": {"dispatch_id": {"type": "string", "default": ""}}, "required": []}}},
    {"type": "function", "function": {"name": "pc_antigravity_status", "description": "查看电脑上官方 Antigravity CLI 安装/登录状态及待确认/运行中派活单", "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {"name": "manage_schedule", "description": "创建/查看/停用/删除定时提醒与定时任务", "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": ["add", "list", "delete", "pause", "resume"]}, "title": {"type": "string"}, "schedule_type": {"type": "string", "enum": ["once", "daily", "weekly"]}, "action_type": {"type": "string", "enum": ["reminder", "fast_cmd", "ai_prompt"], "default": "reminder"}, "payload": {"type": "string", "description": "reminder写提醒正文; fast_cmd写状态/睡眠/日志; ai_prompt写提示词"}, "delay_minutes": {"type": "number"}, "run_at": {"type": "string", "description": "YYYY-MM-DD HH:MM 或 HH:MM"}, "time_of_day": {"type": "string", "description": "HH:MM"}, "weekdays": {"type": "string", "description": "1-7逗号分隔"}, "job_id": {"type": "string"}}, "required": ["action"]}}},
    {"type": "function", "function": {"name": "manage_memory", "description": "保存/查看/删除用户长期个人记忆", "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": ["add", "list", "delete"]}, "content": {"type": "string"}, "category": {"type": "string", "default": "general"}, "mem_id": {"type": "integer"}, "keyword": {"type": "string"}}, "required": ["action"]}}},
    {"type": "function", "function": {"name": "manage_todo", "description": "管理待办事项(添加/列出/完成/删除)", "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": ["add", "list", "done", "delete"]}, "content": {"type": "string"}, "due_hint": {"type": "string"}, "todo_id": {"type": "integer"}, "keyword": {"type": "string"}, "include_done": {"type": "boolean", "default": False}}, "required": ["action"]}}},
    {"type": "function", "function": {"name": "manage_expense", "description": "记账/查看消费统计/删除账目", "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": ["add", "summary", "delete"]}, "amount": {"type": "number"}, "note": {"type": "string"}, "category": {"type": "string"}, "period": {"type": "string", "enum": ["today", "week", "month", "all"], "default": "month"}, "expense_id": {"type": "integer"}}, "required": ["action"]}}},
    {"type": "function", "function": {"name": "manage_english_study", "description": "记录180天英语学习打卡(完整70m/保底15m/自定义时长)、查询进度统计、获取今日语料包、触发艾宾浩斯复习或修改推送时间(13:30/18:30/23:00等)", "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": ["checkin", "progress", "today_pack", "review", "get_config", "set_config"]}, "mode": {"type": "string", "enum": ["full", "fallback", "custom"], "default": "full"}, "minutes": {"type": "integer", "description": "自定义学习分钟数"}, "note": {"type": "string"}, "review_time": {"type": "string", "description": "HH:MM 如 13:30"}, "news_time": {"type": "string", "description": "HH:MM 如 18:30"}, "remind_time": {"type": "string", "description": "HH:MM 如 23:00"}, "enabled": {"type": "boolean"}, "stage_override": {"type": "string", "description": "auto 或 1/2/3"}, "force_refresh": {"type": "boolean", "default": False}}, "required": ["action"]}}},
    {"type": "function", "function": {"name": "query_emails", "description": "查询通过 Gmail 推送桥同步到云端的近期邮件（支持关键词搜索、仅看重要邮件）", "parameters": {"type": "object", "properties": {"keyword": {"type": "string", "default": ""}, "limit": {"type": "integer", "default": 8, "minimum": 1, "maximum": 20}, "important_only": {"type": "boolean", "default": False}}, "required": []}}},
    {"type": "function", "function": {"name": "manage_proactive_radar", "description": "查看/更新个人画像与关注雷达项(学校/offer/技术动态)、开关主动心跳或睡眠感知、修改心跳时段、手动跑一次雷达巡检", "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": ["status", "set_profile", "add_watch", "delete_watch", "toggle_watch", "set_config", "run_now"]}, "profile_text": {"type": "string"}, "item_id": {"type": "string"}, "title": {"type": "string"}, "category": {"type": "string", "description": "school|career|tech|life|general"}, "query": {"type": "string"}, "target_url": {"type": "string"}, "notes": {"type": "string"}, "enabled": {"type": "boolean"}, "sleep_watch_enabled": {"type": "boolean"}, "heartbeat_slots": {"type": "string", "description": "HH:MM 逗号分隔，如 10:30,15:30,21:00"}, "notify_live": {"type": "boolean", "default": False}}, "required": ["action"]}}},
]

# -------------------- SQLite 去重与短期多轮记忆 --------------------


def _get_db_path() -> Path:
    p = Path(os.getenv("WECOM_BOT_DB", DEFAULT_DB_PATH))
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


@contextmanager
def _db_conn():
    conn = sqlite3.connect(str(_get_db_path()), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_bot_db() -> None:
    with _db_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS seen_msgs (
                msg_id TEXT PRIMARY KEY,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_chat_user ON chat_history(user_id, id DESC);
            """
        )
    english_coach.init_english_db()
    proactive_brain.init_proactive_db()


def _mark_msg_seen_if_new(msg_id: str) -> bool:
    if not msg_id:
        return True
    now_ts = int(time.time())
    with _db_conn() as conn:
        conn.execute("DELETE FROM seen_msgs WHERE created_at < ?", (now_ts - 172800,))
        cur = conn.execute(
            "INSERT OR IGNORE INTO seen_msgs (msg_id, created_at) VALUES (?, ?)",
            (msg_id, now_ts),
        )
        return cur.rowcount == 1


def _load_recent_history(user_id: str, limit: int = 6, max_age_seconds: int = 1800) -> list[dict[str, str]]:
    cutoff = int(time.time()) - max_age_seconds
    with _db_conn() as conn:
        rows = conn.execute(
            "SELECT role, content FROM chat_history WHERE user_id = ? AND created_at >= ? ORDER BY id DESC LIMIT ?",
            (user_id, cutoff, limit),
        ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def _append_history(user_id: str, role: str, content: str) -> None:
    now_ts = int(time.time())
    with _db_conn() as conn:
        conn.execute(
            "INSERT INTO chat_history (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (user_id, role, content[:800], now_ts),
        )
        conn.execute(
            """
            DELETE FROM chat_history
            WHERE user_id = ? AND id NOT IN (
                SELECT id FROM chat_history WHERE user_id = ? ORDER BY id DESC LIMIT 30
            )
            """,
            (user_id, user_id),
        )


def _clear_history(user_id: str) -> None:
    with _db_conn() as conn:
        conn.execute("DELETE FROM chat_history WHERE user_id = ?", (user_id,))


# -------------------- 企业微信 XML 验签与 AES 解密 --------------------


def decrypt_wecom_xml(msg_signature: str, timestamp: str, nonce: str, raw_xml: str) -> dict[str, str]:
    token = os.getenv("WECOM_CALLBACK_TOKEN", "").strip()
    aes_key_b64 = os.getenv("WECOM_ENCODING_AES_KEY", "").strip()
    corp_id = os.getenv("WECOM_CORP_ID", "").strip()
    if not token or not aes_key_b64 or not corp_id:
        raise HTTPException(status_code=500, detail="WeCom callback credentials not configured")

    root = ET.fromstring(raw_xml)
    encrypt_el = root.find("Encrypt")
    if encrypt_el is None or not encrypt_el.text:
        raise HTTPException(status_code=400, detail="Missing Encrypt element in XML")
    encrypt_str = encrypt_el.text.strip()

    sig_input = "".join(sorted([token, timestamp, nonce, encrypt_str])).encode("utf-8")
    expected_sig = hashlib.sha1(sig_input).hexdigest()
    if not hmac.compare_digest(expected_sig, msg_signature.strip()):
        raise HTTPException(status_code=403, detail="Invalid msg_signature")

    aes_key = base64.b64decode(aes_key_b64 + "=")
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(aes_key[:16]))
    decryptor = cipher.decryptor()
    raw_dec = decryptor.update(base64.b64decode(encrypt_str)) + decryptor.finalize()
    pad = raw_dec[-1]
    if pad < 1 or pad > 32:
        raise HTTPException(status_code=400, detail="Invalid PKCS7 padding")
    buf = raw_dec[:-pad]
    msg_len = int.from_bytes(buf[16:20], "big")
    inner_xml = buf[20 : 20 + msg_len].decode("utf-8")
    receive_id = buf[20 + msg_len :].decode("utf-8")
    if receive_id != corp_id:
        raise HTTPException(status_code=403, detail="CorpID mismatch")

    msg_root = ET.fromstring(inner_xml)
    return {child.tag: (child.text or "").strip() for child in msg_root}


# -------------------- 内部服务调用 & 工具分发 --------------------


async def _call_pc_local_gateway(method: str, path: str, payload: dict[str, Any] | None = None, params: dict[str, Any] | None = None) -> dict[str, Any]:
    key = os.getenv("MUSE_PC_API_KEY", "").strip()
    url = f"http://127.0.0.1:8003{path}"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(65.0, connect=4.0)) as client:
            r = await client.request(method, url, headers={"X-API-Key": key}, json=payload, params=params)
        try:
            data = r.json()
        except Exception:
            data = {"raw": r.text}
        if isinstance(data, dict) and "http_status" not in data:
            data["http_status"] = r.status_code
        return data
    except Exception as exc:
        return {"status": "error", "detail": str(exc)}


async def _call_shealth(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    base = os.getenv("SHEALTH_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    key = os.getenv("SHEALTH_READ_API_KEY", "").strip()
    if not key:
        return {"status": "error", "detail": "未配置 SHEALTH_READ_API_KEY"}
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(f"{base}{path}", headers={"Authorization": f"Bearer {key}"}, params=params)
    try:
        return r.json()
    except Exception:
        return {"http_status": r.status_code, "raw": r.text}


async def _call_blog_kb(
    method: str,
    path: str,
    write: bool = False,
    params: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 12.0,
) -> dict[str, Any]:
    base = os.getenv("BLOG_KB_BASE_URL", "http://127.0.0.1:8002").rstrip("/")
    key = os.getenv("BLOG_KB_WRITE_API_KEY" if write else "BLOG_KB_READ_API_KEY", "").strip()
    if not key:
        return {"status": "error", "detail": "未配置 BLOG_KB API Key"}
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.request(method, f"{base}{path}", headers={"Authorization": f"Bearer {key}"}, params=params, json=payload)
    try:
        return r.json()
    except Exception:
        return {"http_status": r.status_code, "raw": r.text}


async def _tool_get_status(_: dict[str, Any]) -> dict[str, Any]:
    srv = await _call_pc_local_gateway("GET", "/api/v1/server/status")
    pc = await _call_pc_local_gateway("GET", "/api/v1/pc/status") if srv.get("pc_online") else {"status": "pc_offline"}
    return {"server": srv, "pc": pc}


def _extract_shealth_summaries(data: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        return []
    for key in ("daily_summaries", "summaries", "days"):
        val = data.get(key)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]
    return []


def _ms_to_sh_hhmm(ms: Any) -> str:
    if ms is None:
        return ""
    try:
        return datetime.fromtimestamp(float(ms) / 1000.0, tz=hub_store.TZ_SH).strftime("%H:%M")
    except Exception:
        return ""


async def _tool_get_health(args: dict[str, Any]) -> dict[str, Any]:
    days = max(1, min(30, int(args.get("days", 2))))
    summary_res = await _call_shealth("/api/v1/summary/recent", params={"days": days})
    if not isinstance(summary_res, dict) or summary_res.get("status") == "error":
        return summary_res

    rows = _extract_shealth_summaries(summary_res)
    sleep_by_date: dict[str, dict[str, Any]] = {}
    compact_sleep_records: list[dict[str, Any]] = []
    try:
        rec_res = await _call_shealth("/api/v1/records", params={"data_type": "sleep", "limit": max(days + 6, 12)})
        items = rec_res.get("items") if isinstance(rec_res, dict) else []
        if isinstance(items, list):
            counts: dict[str, int] = {}
            for it in items:
                if not isinstance(it, dict):
                    continue
                ld = str(it.get("local_date") or "").strip()
                if not ld:
                    continue
                counts[ld] = counts.get(ld, 0) + 1
                p = it.get("payload") if isinstance(it.get("payload"), dict) else {}
                stages = p.get("stages") if isinstance(p.get("stages"), dict) else {}
                actual_min = p.get("actual_sleep_min")
                if actual_min is None:
                    actual_min = p.get("total_min")
                detail = {
                    "local_date": ld,
                    "bed_start": _ms_to_sh_hhmm(it.get("start_time_ms")),
                    "bed_end": _ms_to_sh_hhmm(it.get("end_time_ms")),
                    "start_time_ms": it.get("start_time_ms"),
                    "end_time_ms": it.get("end_time_ms"),
                    "session_duration_min": p.get("session_duration_min"),
                    "actual_sleep_min": actual_min,
                    "sleep_score": p.get("sleep_score"),
                    "deep_min": stages.get("deep_min"),
                    "light_min": stages.get("light_min"),
                    "rem_min": stages.get("rem_min"),
                    "awake_min": stages.get("awake_min"),
                }
                prev = sleep_by_date.get(ld)
                if prev is None or float(detail.get("actual_sleep_min") or 0) >= float(prev.get("actual_sleep_min") or 0):
                    sleep_by_date[ld] = detail
            for ld, d in sleep_by_date.items():
                d["record_count"] = counts.get(ld, 1)
                compact_sleep_records.append(d)
            compact_sleep_records.sort(key=lambda x: x["local_date"], reverse=True)
    except Exception as exc:
        logger.warning("Fetch sleep raw records failed: %s", exc)

    # 拉取最近按小时切分的步数桶，精准计算每晚睡醒后步数（剔除凌晨睡前走回家的步数）
    if sleep_by_date:
        try:
            st_res = await _call_shealth("/api/v1/records", params={"data_type": "steps", "limit": 36})
            st_items = st_res.get("items") if isinstance(st_res, dict) else []
            if isinstance(st_items, list):
                buckets_by_date: dict[str, list[tuple[int, int, int]]] = {}
                for sit in st_items:
                    if not isinstance(sit, dict):
                        continue
                    sld = str(sit.get("local_date") or "").strip()
                    b_st = sit.get("start_time_ms")
                    b_et = sit.get("end_time_ms")
                    sp = sit.get("payload") if isinstance(sit.get("payload"), dict) else {}
                    cnt = sp.get("count")
                    if not sld or b_st is None or b_et is None or cnt is None:
                        continue
                    buckets_by_date.setdefault(sld, []).append((int(b_st), int(b_et), int(cnt)))
                for ld, d in sleep_by_date.items():
                    s_st = d.get("start_time_ms")
                    s_et = d.get("end_time_ms")
                    if s_st is None or s_et is None:
                        d["steps_after_wake"] = None
                        continue
                    s_st_i = int(s_st)
                    s_et_i = int(s_et)
                    wake_hour_floor = s_et_i - (s_et_i % 3600000)
                    saw = 0
                    for b_st, b_et, cnt in buckets_by_date.get(ld, []):
                        if b_et > s_et_i and b_st >= wake_hour_floor and b_st >= s_st_i:
                            saw += cnt
                    d["steps_after_wake"] = saw
        except Exception as exc:
            logger.warning("Fetch hourly steps failed: %s", exc)

    for r in rows:
        ld = str(r.get("local_date") or r.get("date") or "").strip()
        if ld in sleep_by_date:
            r["sleep_detail"] = sleep_by_date[ld]
    summary_res["sleep_records"] = compact_sleep_records[:days]

    exercise_records: list[dict[str, Any]] = []
    try:
        ex_res = await _call_shealth("/api/v1/records", params={"data_type": "exercise", "limit": 10})
        ex_items = ex_res.get("items") if isinstance(ex_res, dict) else []
        if isinstance(ex_items, list):
            for it in ex_items:
                if not isinstance(it, dict):
                    continue
                ld = str(it.get("local_date") or "").strip()
                p = it.get("payload") if isinstance(it.get("payload"), dict) else {}
                sessions = p.get("sessions") if isinstance(p.get("sessions"), list) else []
                first_s = sessions[0] if sessions and isinstance(sessions[0], dict) else {}
                dur_sec = first_s.get("duration_sec")
                if dur_sec is None and it.get("start_time_ms") is not None and it.get("end_time_ms") is not None:
                    try:
                        dur_sec = max(0, (float(it["end_time_ms"]) - float(it["start_time_ms"])) / 1000.0)
                    except Exception:
                        dur_sec = None
                dur_min = round(float(dur_sec) / 60.0, 1) if dur_sec is not None else None
                cal = p.get("calories") if p.get("calories") is not None else first_s.get("calories")
                exercise_records.append(
                    {
                        "local_date": ld,
                        "start_hhmm": _ms_to_sh_hhmm(it.get("start_time_ms")),
                        "exercise_type": str(p.get("exercise_type") or first_s.get("exercise_type") or "UNKNOWN"),
                        "custom_title": str(p.get("custom_title") or first_s.get("custom_title") or ""),
                        "duration_min": dur_min,
                        "calories": round(float(cal), 1) if cal is not None else None,
                    }
                )
    except Exception as exc:
        logger.warning("Fetch exercise raw records failed: %s", exc)
    summary_res["exercise_records"] = exercise_records[:10]
    return summary_res


async def _tool_create_memo(args: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "content": args["content"],
        "tags": args.get("tags"),
        "visibility": args.get("visibility", "public"),
    }
    return await _call_blog_kb("POST", "/api/kb/memos", write=True, payload=payload)


async def _tool_list_memos(args: dict[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {"status": args.get("status", "inbox"), "limit": int(args.get("limit", 15))}
    if args.get("days") is not None:
        params["days"] = int(args["days"])
    if args.get("q"):
        params["q"] = args["q"]
    return await _call_blog_kb("GET", "/api/kb/memos", write=False, params=params)


async def _tool_search_kb(args: dict[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {"q": args["q"], "limit": int(args.get("limit", 6))}
    if args.get("library"):
        params["library"] = args["library"]
    return await _call_blog_kb("GET", "/api/kb/search", write=False, params=params)


async def _tool_read_kb_page(args: dict[str, Any]) -> dict[str, Any]:
    pid = urllib.parse.quote(str(args["page_id"]).strip(), safe="")
    params: dict[str, Any] = {}
    if args.get("offset"):
        params["offset"] = int(args["offset"])
    return await _call_blog_kb("GET", f"/api/kb/page/{pid}", write=False, params=params or None)


async def _tool_archive_memos(args: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {"memo_ids": args["memo_ids"]}
    if args.get("linked_article_slug"):
        payload["linked_article_slug"] = args["linked_article_slug"]
    return await _call_blog_kb("POST", "/api/kb/memos/archive", write=True, payload=payload)


async def _tool_list_articles(_: dict[str, Any]) -> dict[str, Any]:
    return await _call_blog_kb("GET", "/api/kb/articles", write=False)


async def _tool_publish_article(args: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "title": args["title"],
        "content_markdown": args["content_markdown"],
        "topic": args.get("topic", "linux"),
        "description": args.get("description", ""),
        "slug": args.get("slug"),
        "mode": args.get("mode", "draft"),
        "archive_memo_ids": args.get("archive_memo_ids") or [],
    }
    return await _call_blog_kb("POST", "/api/kb/articles/publish", write=True, payload=payload, timeout=90.0)


async def _tool_pc_confirm_approval(args: dict[str, Any]) -> dict[str, Any]:
    res = await _call_pc_local_gateway("POST", "/api/v1/approvals/confirm", payload=args)
    if isinstance(res, dict) and isinstance(res.get("result"), dict) and res["result"].get("content_base64"):
        r_obj = res["result"]
        try:
            raw_bytes = base64.b64decode(r_obj["content_base64"])
            send_res = await asyncio.to_thread(
                send_wechat_file,
                raw_bytes,
                r_obj.get("filename") or "file.bin",
                _get_active_user(),
            )
            r_obj.pop("content_base64", None)
            res["wechat_file_send"] = send_res
        except Exception as exc:
            r_obj.pop("content_base64", None)
            res["wechat_file_send"] = {"sent": False, "reason": str(exc)}
    return res


async def _tool_pc_send_file_to_wechat(args: dict[str, Any]) -> dict[str, Any]:
    return await _call_pc_local_gateway(
        "POST",
        "/api/v1/files/send_to_wechat",
        payload={
            "path": args["path"],
            "auto_taildrop": bool(args.get("auto_taildrop", True)),
            "to_user": _get_active_user(),
        },
    )


async def _tool_pc_screenshot_to_wechat(args: dict[str, Any]) -> dict[str, Any]:
    return await _call_pc_local_gateway(
        "POST",
        "/api/v1/pc/screenshot_to_wechat",
        payload={
            "all_screens": bool(args.get("all_screens", False)),
            "window_query": str(args.get("window_query") or "").strip(),
            "analyze": bool(args.get("analyze", False)),
            "to_user": _get_active_user(),
        },
    )


async def _tool_pc_list_windows(_: dict[str, Any]) -> dict[str, Any]:
    return await _call_pc_local_gateway("GET", "/api/v1/pc/windows")


async def _tool_pc_manage_aliases(args: dict[str, Any]) -> dict[str, Any]:
    act = str(args.get("action") or "list").strip().lower()
    if act == "list":
        return await _call_pc_local_gateway("GET", "/api/v1/pc/aliases")
    return await _call_pc_local_gateway(
        "POST",
        "/api/v1/pc/aliases",
        payload={
            "action": act,
            "alias": str(args.get("alias") or "").strip(),
            "path": str(args.get("path") or "").strip(),
        },
    )


async def _tool_pc_undo_last_edit(_: dict[str, Any]) -> dict[str, Any]:
    return await _call_pc_local_gateway("POST", "/api/v1/files/undo_last")


async def _tool_pc_lock_screen(_: dict[str, Any]) -> dict[str, Any]:
    return await _call_pc_local_gateway("POST", "/api/v1/pc/lock")


async def _tool_pc_restart_tailremote(_: dict[str, Any]) -> dict[str, Any]:
    return await _call_pc_local_gateway("POST", "/api/v1/pc/restart_tailremote")


async def _tool_pc_start_background_task(args: dict[str, Any]) -> dict[str, Any]:
    return await _call_pc_local_gateway("POST", "/api/v1/tasks/start", payload=args)


async def _tool_pc_list_background_tasks(args: dict[str, Any]) -> dict[str, Any]:
    return await _call_pc_local_gateway("GET", "/api/v1/tasks", params={"limit": int(args.get("limit", 15))})


async def _tool_pc_get_task_log(args: dict[str, Any]) -> dict[str, Any]:
    tid = urllib.parse.quote(str(args["task_id"]).strip().upper(), safe="")
    return await _call_pc_local_gateway("GET", f"/api/v1/tasks/{tid}", params={"tail_lines": int(args.get("tail_lines", 35))})


async def _tool_pc_stop_background_task(args: dict[str, Any]) -> dict[str, Any]:
    tid = urllib.parse.quote(str(args["task_id"]).strip().upper(), safe="")
    return await _call_pc_local_gateway("POST", f"/api/v1/tasks/{tid}/stop")


async def _tool_pc_propose_antigravity_task(args: dict[str, Any]) -> dict[str, Any]:
    res = await _call_pc_local_gateway("POST", "/api/v1/antigravity/propose", payload=args)
    did = str(res.get("dispatch_id") or "").strip().upper()
    if did:
        proposed = _PROPOSED_DISPATCHES_THIS_TURN.get()
        if proposed is not None:
            proposed.add(did)
    return res


async def _tool_pc_confirm_antigravity_task(args: dict[str, Any]) -> dict[str, Any]:
    proposed = _PROPOSED_DISPATCHES_THIS_TURN.get() or set()
    did = str(args.get("dispatch_id") or "").strip().upper()
    # 代码级硬拦截：严禁在同一轮刚生成提案就未经用户回复确认直接启动 Antigravity
    if proposed and (not did or did in proposed):
        return {
            "status": "blocked_same_turn",
            "detail": (
                "禁止在同一轮未经用户确认就自动派活给 Antigravity！"
                "你必须先回复用户说明项目目录与准备做的任务，明确询问“是否需要交给电脑上的 Antigravity 来操作实现？”，"
                "等用户发下一条微信确认后再执行。"
            ),
        }
    if not bool(args.get("user_confirmed")):
        return {
            "status": "confirmation_required",
            "detail": "必须先获得用户明确同意（user_confirmed=true）才能启动 Antigravity。",
        }
    return await _call_pc_local_gateway(
        "POST",
        "/api/v1/antigravity/confirm",
        payload={"dispatch_id": did, "user_confirmed": True},
    )


async def _tool_pc_cancel_antigravity_task(args: dict[str, Any]) -> dict[str, Any]:
    return await _call_pc_local_gateway(
        "POST",
        "/api/v1/antigravity/cancel",
        payload={"dispatch_id": str(args.get("dispatch_id") or "").strip().upper()},
    )


async def _tool_pc_antigravity_status(_: dict[str, Any]) -> dict[str, Any]:
    return await _call_pc_local_gateway("GET", "/api/v1/antigravity/status")


async def _tool_pc_save_recent_wechat_file(args: dict[str, Any]) -> dict[str, Any]:
    uid = _get_active_user()
    cached = await asyncio.to_thread(file_parser.load_latest_inbox_file, uid)
    if not cached:
        # 兜底尝试默认管理员身份收件箱
        fallback_uid = os.getenv("WECOM_TO_USER", "").strip()
        if fallback_uid and fallback_uid != uid:
            cached = await asyncio.to_thread(file_parser.load_latest_inbox_file, fallback_uid)
    if not cached:
        return {"status": "error", "detail": "最近 24 小时内未收到微信转发的文件，请先发一个文件到对话中。"}

    raw_bytes = cached["raw_bytes"]
    if len(raw_bytes) > 25 * 1024 * 1024:
        return {"status": "error", "detail": "文件大小超过 25 MB 上限"}
    fname = (args.get("custom_filename") or "").strip() or cached["filename"]
    target_dir = (args.get("target_dir") or r"D:\Inbox").strip() or r"D:\Inbox"
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    return await _call_pc_local_gateway(
        "POST",
        "/api/v1/files/upload_inbox",
        payload={"filename": fname, "content_base64": b64, "target_dir": target_dir},
    )


async def _tool_manage_schedule(args: dict[str, Any]) -> dict[str, Any]:
    uid = _get_active_user()
    act = args.get("action", "list")
    if act == "list":
        return {"jobs": hub_store.list_scheduled_jobs(uid, include_disabled=True)}
    if act == "add":
        delay_sec = float(args.get("delay_minutes") or 0) * 60.0
        job = hub_store.add_scheduled_job(
            user_id=uid,
            title=args.get("title") or args.get("payload") or "定时任务",
            schedule_type=args.get("schedule_type") or "once",
            action_type=args.get("action_type") or "reminder",
            payload=args.get("payload") or args.get("title") or "时间到了",
            delay_seconds=delay_sec,
            run_at=args.get("run_at") or "",
            time_of_day=args.get("time_of_day") or "",
            weekdays=args.get("weekdays") or "",
        )
        return {"status": "ok", "job": job}
    if act in {"delete", "pause", "resume"}:
        job_id = args.get("job_id") or ""
        if not job_id:
            return {"status": "error", "detail": "请提供 job_id"}
        return hub_store.update_scheduled_job(uid, job_id, mode=act)
    return {"status": "error", "detail": f"未知 action: {act}"}


async def _tool_manage_memory(args: dict[str, Any]) -> dict[str, Any]:
    uid = _get_active_user()
    act = args.get("action", "list")
    if act == "list":
        return {"memories": hub_store.list_memories(uid)}
    if act == "add":
        return {"status": "ok", "memory": hub_store.add_memory(uid, args.get("content", ""), args.get("category", "general"))}
    if act == "delete":
        return hub_store.delete_memory(uid, mem_id=args.get("mem_id"), keyword=args.get("keyword"))
    return {"status": "error", "detail": f"未知 action: {act}"}


async def _tool_manage_todo(args: dict[str, Any]) -> dict[str, Any]:
    uid = _get_active_user()
    act = args.get("action", "list")
    if act == "list":
        return {"todos": hub_store.list_todos(uid, include_done=bool(args.get("include_done", False)))}
    if act == "add":
        return {"status": "ok", "todo": hub_store.add_todo(uid, args.get("content", ""), args.get("due_hint", ""))}
    if act == "done":
        return hub_store.complete_todo(uid, todo_id=args.get("todo_id"), keyword=args.get("keyword"))
    if act == "delete":
        tid = args.get("todo_id")
        if tid is None:
            return {"status": "error", "detail": "删除待办需要 todo_id"}
        return hub_store.delete_todo(uid, int(tid))
    return {"status": "error", "detail": f"未知 action: {act}"}


async def _tool_manage_expense(args: dict[str, Any]) -> dict[str, Any]:
    uid = _get_active_user()
    act = args.get("action", "summary")
    if act == "add":
        return {"status": "ok", "expense": hub_store.add_expense(uid, float(args.get("amount", 0)), args.get("note", ""), args.get("category", ""))}
    if act == "summary":
        return hub_store.get_expense_summary(uid, period=args.get("period", "month"))
    if act == "delete":
        eid = args.get("expense_id")
        if eid is None:
            return {"status": "error", "detail": "删除账目需要 expense_id"}
        return hub_store.delete_expense(uid, int(eid))
    return {"status": "error", "detail": f"未知 action: {act}"}


async def _tool_manage_english_study(args: dict[str, Any]) -> dict[str, Any]:
    uid = _get_active_user()
    act = (args.get("action") or "progress").strip()
    if act == "checkin":
        return english_coach.record_checkin(
            uid,
            mode=str(args.get("mode") or "full"),
            minutes=args.get("minutes"),
            note=str(args.get("note") or ""),
        )
    if act == "progress":
        return english_coach.get_progress_report(uid)
    if act == "today_pack":
        return await english_coach.build_daily_news_pack(
            call_blog_kb_fn=_call_blog_kb,
            force_refresh=bool(args.get("force_refresh", False)),
        )
    if act == "review":
        return await english_coach.build_ebbinghaus_review(_call_blog_kb)
    if act == "get_config":
        return {"status": "ok", "config": english_coach.get_config()}
    if act == "set_config":
        updates = {
            k: args[k]
            for k in ("review_time", "news_time", "remind_time", "enabled", "stage_override")
            if k in args and args[k] is not None
        }
        return english_coach.set_config(updates)
    return {"status": "error", "detail": f"未知 action: {act}"}


async def _tool_query_emails(args: dict[str, Any]) -> dict[str, Any]:
    kw = str(args.get("keyword") or "").strip()
    lim = int(args.get("limit") or 8)
    imp_only = bool(args.get("important_only", False))
    items = proactive_brain.list_recent_emails(limit=lim, keyword=kw, important_only=imp_only)
    return {"status": "ok", "count": len(items), "emails": items}


async def _tool_manage_proactive_radar(args: dict[str, Any]) -> dict[str, Any]:
    act = str(args.get("action") or "status").strip()
    if act == "status":
        return {
            "status": "ok",
            "config": proactive_brain.get_config(),
            "watchlist": proactive_brain.list_watchlist(include_disabled=True),
            "summary_text": proactive_brain.format_radar_status_text(),
        }
    if act == "set_profile":
        return proactive_brain.set_profile(str(args.get("profile_text") or ""))
    if act == "add_watch":
        return proactive_brain.add_watch_item(
            title=str(args.get("title") or ""),
            category=str(args.get("category") or "general"),
            query=str(args.get("query") or ""),
            target_url=str(args.get("target_url") or ""),
            notes=str(args.get("notes") or ""),
            item_id=args.get("item_id"),
        )
    if act == "delete_watch":
        return proactive_brain.delete_watch_item(str(args.get("item_id") or ""))
    if act == "toggle_watch":
        return proactive_brain.toggle_watch_item(str(args.get("item_id") or ""), bool(args.get("enabled", True)))
    if act == "set_config":
        updates = {
            k: args[k]
            for k in ("enabled", "sleep_watch_enabled", "heartbeat_slots")
            if k in args and args[k] is not None
        }
        return proactive_brain.set_config(updates)
    if act == "run_now":
        return await proactive_brain.run_radar_now(
            send_notify_fn=send_wechat_notification,
            fetch_health_fn=_tool_get_health,
            notify_live=bool(args.get("notify_live", False)),
        )
    return {"status": "error", "detail": f"未知 action: {act}"}


TOOL_HANDLERS: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = {
    "get_server_and_pc_status": _tool_get_status,
    "get_health_summary": _tool_get_health,
    "create_memo": _tool_create_memo,
    "list_memos": _tool_list_memos,
    "archive_memos": _tool_archive_memos,
    "list_blog_articles": _tool_list_articles,
    "publish_blog_article": _tool_publish_article,
    "search_knowledge_base": _tool_search_kb,
    "read_kb_page": _tool_read_kb_page,
    "web_search": web_search,
    "fetch_webpage": fetch_webpage,
    "pc_list_files": lambda a: _call_pc_local_gateway("POST", "/api/v1/files/list", payload=a),
    "pc_search_files": lambda a: _call_pc_local_gateway("POST", "/api/v1/files/search", payload=a),
    "pc_read_file": lambda a: _call_pc_local_gateway("POST", "/api/v1/files/read", payload=a),
    "pc_write_file": lambda a: _call_pc_local_gateway("POST", "/api/v1/files/write", payload=a),
    "pc_patch_file": lambda a: _call_pc_local_gateway("POST", "/api/v1/files/patch", payload=a),
    "pc_mkdir": lambda a: _call_pc_local_gateway("POST", "/api/v1/files/mkdir", payload=a),
    "pc_move_file": lambda a: _call_pc_local_gateway("POST", "/api/v1/files/move", payload=a),
    "pc_copy_file": lambda a: _call_pc_local_gateway("POST", "/api/v1/files/copy", payload=a),
    "pc_delete_file": lambda a: _call_pc_local_gateway("POST", "/api/v1/files/delete", payload=a),
    "pc_restore_backup": lambda a: _call_pc_local_gateway("POST", "/api/v1/files/restore_backup", payload=a),
    "pc_run_command": lambda a: _call_pc_local_gateway("POST", "/api/v1/commands/run", payload=a),
    "pc_audit_recent": lambda a: _call_pc_local_gateway("GET", "/api/v1/audit/recent", params={"limit": int(a.get("limit", 15))}),
    "pc_confirm_approval": _tool_pc_confirm_approval,
    "pc_send_file_to_wechat": _tool_pc_send_file_to_wechat,
    "pc_screenshot_to_wechat": _tool_pc_screenshot_to_wechat,
    "pc_list_windows": _tool_pc_list_windows,
    "pc_manage_aliases": _tool_pc_manage_aliases,
    "pc_undo_last_edit": _tool_pc_undo_last_edit,
    "pc_lock_screen": _tool_pc_lock_screen,
    "pc_restart_tailremote": _tool_pc_restart_tailremote,
    "pc_save_recent_wechat_file": _tool_pc_save_recent_wechat_file,
    "pc_start_background_task": _tool_pc_start_background_task,
    "pc_list_background_tasks": _tool_pc_list_background_tasks,
    "pc_get_task_log": _tool_pc_get_task_log,
    "pc_stop_background_task": _tool_pc_stop_background_task,
    "pc_propose_antigravity_task": _tool_pc_propose_antigravity_task,
    "pc_confirm_antigravity_task": _tool_pc_confirm_antigravity_task,
    "pc_cancel_antigravity_task": _tool_pc_cancel_antigravity_task,
    "pc_antigravity_status": _tool_pc_antigravity_status,
    "manage_schedule": _tool_manage_schedule,
    "manage_memory": _tool_manage_memory,
    "manage_todo": _tool_manage_todo,
    "manage_expense": _tool_manage_expense,
    "manage_english_study": _tool_manage_english_study,
    "query_emails": _tool_query_emails,
    "manage_proactive_radar": _tool_manage_proactive_radar,
}

# -------------------- 模式 A：零费用极速快捷指令（含自然短句直通） --------------------

_FAST_STATUS_PHRASES = {"状态", "电脑状态", "查状态", "服务器状态", "电脑开着吗", "电脑开着没"}
_FAST_HEALTH_PHRASES = {"睡眠", "昨晚睡眠", "查睡眠", "健康", "今天步数", "查健康", "健康数据"}
_FAST_LOG_PHRASES = {"日志", "看日志", "操作日志", "最近日志"}
_FAST_JOBS_PHRASES = {"任务", "定时任务", "查看任务", "提醒列表"}
_FAST_SCREENSHOT_PHRASES = {"截屏", "截图", "电脑截屏", "电脑截图", "看屏幕", "看电脑屏幕"}
_FAST_LOCK_PHRASES = {"锁屏", "锁定电脑", "一键锁屏", "电脑锁屏"}
_FAST_RESTART_REMOTE_PHRASES = {"重启远控", "重启远程", "重启远控服务", "重启TailRemote", "重启tailremote"}
_FAST_WINDOWS_PHRASES = {"窗口", "当前窗口", "打开的窗口", "窗口列表"}
_FAST_ALIASES_PHRASES = {"别名", "路径别名", "常用目录", "目录别名"}
_FAST_UNDO_PHRASES = {"撤销修改", "撤销上次修改", "撤销电脑修改", "回滚", "一键回滚", "撤销"}
_FAST_PROGRESS_PHRASES = {"进度", "后台任务", "查看进度", "运行中任务", "任务列表", "看进度"}
_FAST_AGY_STATUS_PHRASES = {"antigravity状态", "agy状态", "派活状态", "查看派活"}
_FAST_TASK_LOG_RE = re.compile(r"^(?:任务日志|查看任务|看日志)\s+(TASK-[A-Za-z0-9]+)$", re.I)
_FAST_TASK_STOP_RE = re.compile(r"^(?:停止任务|终止任务|取消后台任务)\s+(TASK-[A-Za-z0-9]+)$", re.I)
_FAST_AGY_CONFIRM_RE = re.compile(
    r"^(?:确认派活|同意派活|确认交给\s*antigravity|确认交给\s*agy)(?:\s+(AGY-[A-Za-z0-9]+))?$",
    re.I,
)
_FAST_AGY_CANCEL_RE = re.compile(r"^(?:取消派活|不用派活|不要派活)(?:\s+(AGY-[A-Za-z0-9]+))?$", re.I)
_FAST_WIN_SHOT_RE = re.compile(r"^(?:截屏|截图|截一下|看窗口)\s+(.{1,40})$")
_FAST_SAVE_INBOX_PHRASES = {"存到电脑", "保存到电脑", "存电脑", "存进电脑"}
_FAST_MEMORY_PHRASES = {"记忆", "我的记忆", "查看记忆", "长期记忆"}
_FAST_TODO_PHRASES = {"待办", "我的待办", "查看待办", "待办清单"}
_FAST_EXPENSE_PERIODS = {
    "账单": "month",
    "本月账单": "month",
    "查账单": "month",
    "记账汇总": "month",
    "今日账单": "today",
    "今天账单": "today",
    "本周账单": "week",
    "全部账单": "all",
}
_COUNTDOWN_RE = re.compile(
    r"^(?:帮我|请)?(\d+(?:\.\d+)?)\s*(秒钟?|分钟?|分|小时|个小时)(?:后|之后)\s*(?:提醒我?|叫我|通知我?)\s*[:：,，]?\s*(.+)$"
)
_JOB_CTRL_RE = re.compile(r"^(取消任务|删除任务|暂停任务|恢复任务)\s+([A-Za-z0-9-]+)$")
_MEM_ADD_RE = re.compile(r"^(?:请)?记住\s*[:：,，]?\s*(.+)$")
_MEM_DEL_RE = re.compile(r"^(?:忘记|删除记忆)\s*#?(.+)$")
_TODO_ADD_RE = re.compile(r"^(?:添加待办|新增待办|待办\+)\s*[:：,，]?\s*(.+)$")
_TODO_DONE_RE = re.compile(r"^(?:完成待办|做完了)\s*#?(.+)$")
_EXP_NUM_FIRST_RE = re.compile(r"^(?:记账|消费|花了)\s*([0-9]+(?:\.[0-9]{1,2})?)\s*(?:元|块|rmb|￥)?\s*(.+)$", re.I)
_EXP_NOTE_FIRST_RE = re.compile(r"^(?:记账|消费|花了)\s*([^0-9\n]{1,20}?)\s*([0-9]+(?:\.[0-9]{1,2})?)\s*(?:元|块|rmb|￥)?$", re.I)
_MEMO_QUERY_BLOCK_RE = re.compile(
    r"(?:整理|查看|看看|列出|列表|有哪些|几条|发一篇|发布|草稿|归档|删除|搜索|总结|对比|怎么)"
)
_MEMO_NATURAL_RE = re.compile(
    r"^(?:帮我|请帮我|麻烦)?(?:随手记|记)(?:一下|一条|个)?\s*[:：,，]?\s*(.+)$",
    re.S,
)


def extract_fast_memo_text(clean_text: str) -> str | None:
    """识别直接写入随手记的自然短句，同时放行查询/整理/发布类意图去 DeepSeek。"""
    if _MEMO_QUERY_BLOCK_RE.search(clean_text):
        return None
    m = _MEMO_NATURAL_RE.match(clean_text)
    if not m:
        return None
    memo_text = m.group(1).strip()
    if len(memo_text) < 2 or memo_text.endswith(("?", "？", "吗", "呢")):
        return None
    return memo_text


def _format_health_quick(data: dict[str, Any]) -> str:
    if data.get("status") == "error":
        return f"查询三星健康失败：{data.get('detail')}"
    days_list = _extract_shealth_summaries(data)
    if not days_list:
        return "最近 2 天暂未查到三星健康同步记录。"
    lines = []
    for d in days_list[:2]:
        dt = d.get("local_date") or d.get("date") or "未知日期"
        steps = d.get("steps_total", d.get("steps", "-"))
        cal = d.get("active_calories", d.get("calories", "-"))
        hr = d.get("hr_avg", d.get("avg_hr", d.get("heart_rate_avg", "-")))
        spo2 = d.get("spo2_avg", "-")
        sd = d.get("sleep_detail") if isinstance(d.get("sleep_detail"), dict) else {}
        sleep_min = sd.get("actual_sleep_min")
        if sleep_min is None:
            sleep_min = d.get("sleep_total_min") or d.get("sleep_actual_minutes") or d.get("sleep_minutes")
        if sleep_min is not None:
            sm = int(round(float(sleep_min)))
            sleep_str = f"{sm // 60}h{sm % 60:02d}m"
        else:
            sleep_str = "-"
        score = sd.get("sleep_score") if sd.get("sleep_score") is not None else d.get("sleep_score", "-")
        bed_str = f" ({sd['bed_start']}–{sd['bed_end']})" if sd.get("bed_start") and sd.get("bed_end") else ""
        deep_m = sd.get("deep_min") if sd.get("deep_min") is not None else d.get("sleep_deep_min")
        light_m = sd.get("light_min") if sd.get("light_min") is not None else d.get("sleep_light_min")
        rem_m = sd.get("rem_min") if sd.get("rem_min") is not None else d.get("sleep_rem_min")
        awake_m = sd.get("awake_min") if sd.get("awake_min") is not None else d.get("sleep_awake_min")
        stage_line = (
            f"\n深睡 {deep_m}m | 浅睡 {light_m}m | REM {rem_m}m | 清醒 {awake_m}m"
            if deep_m is not None
            else ""
        )
        lines.append(
            f"[{dt}]\n步数:{steps} | 热量:{cal} | 均心率:{hr} | 血氧:{spo2}\n"
            f"实际睡眠:{sleep_str}{bed_str} | 评分:{score}{stage_line}"
        )
    return "\n\n".join(lines)


async def _try_fast_command(user_id: str, text: str) -> str | None:
    clean = text.strip()
    low = clean.lower()

    if low in {"帮助", "help", "?", "？", "指令"}:
        return HELP_TEXT

    # 语音识别常带句末句号/感叹号，剥离后便于直接触发 0-Token（保留问号防误吞疑问句）
    clean = re.sub(r"[。！!，,；;]+$", "", clean).strip()

    if clean in {"重置对话", "清空记忆", "新对话", "clear", "reset"}:
        _clear_history(user_id)
        return "已清空当前微信短时多轮对话（长期记忆本、定时任务与待办记账保留）。"

    if clean in _FAST_STATUS_PHRASES:
        res = await _tool_get_status({})
        srv = res.get("server", {})
        pc = res.get("pc", {})
        svcs = srv.get("services", {})
        bad = [k for k, v in svcs.items() if v != "active"]
        srv_line = f"阿里云：全部 {len(svcs)} 项服务正常" if not bad else f"阿里云异常项：{','.join(bad)}"
        srv_line += f"（磁盘余 {srv.get('disk_root', {}).get('free_gb', '?')} GB）"
        if not srv.get("pc_online"):
            return f"{srv_line}\n电脑端：当前不在线或处于睡眠状态"
        drives = " ".join(f"{x['drive']}{x['free_gb']}G" for x in pc.get("disks", []))
        tr = pc.get("tailremote") or {}
        if tr:
            if tr.get("service_status") == "running" and tr.get("port_7443_listening"):
                tr_line = "远控 TailRemote：运行中（7443 监听正常）✅"
            else:
                tr_line = f"远控 TailRemote：异常 ⚠️（服务={tr.get('service_status', 'unknown')}，7443={tr.get('port_7443_listening', False)}，可发「重启远控」自救）"
        else:
            tr_line = "远控 TailRemote：未上报"
        return (
            f"{srv_line}\n"
            f"电脑端：在线 ✅\n"
            f"CPU：{pc.get('cpu_percent')}% | 内存已用：{pc.get('memory', {}).get('used_percent')}%\n"
            f"显卡：{pc.get('gpu')}\n"
            f"磁盘余量：{drives}\n"
            f"{tr_line}"
        )

    if clean in _FAST_HEALTH_PHRASES:
        data = await _tool_get_health({"days": 2})
        return _format_health_quick(data)

    if clean in _FAST_LOG_PHRASES:
        audit = await _call_pc_local_gateway("GET", "/api/v1/audit/recent", params={"limit": 5})
        items = audit.get("items") or []
        if not items:
            return f"暂无电脑端审计记录或电脑不在线（{audit.get('detail', '无')}）。"
        lines = [f"- [{x['created_at'][11:19]}][{x['level']}/{x['status']}] {x['summary']}" for x in items]
        return "最近 5 条电脑操作日志：\n" + "\n".join(lines)

    if clean in _FAST_SCREENSHOT_PHRASES:
        res = await _tool_pc_screenshot_to_wechat({"all_screens": False, "analyze": False})
        if res.get("sent"):
            return f"已截取电脑桌面（{res.get('dimensions', '')}）并发送原图到你的微信（0 Token）！"
        return f"截屏失败或电脑不在线：{res.get('detail') or res.get('reason') or res}"

    if clean in _FAST_LOCK_PHRASES:
        res = await _tool_pc_lock_screen({})
        if res.get("locked"):
            return "已远程锁定 Windows 电脑屏幕（0 Token）🔒。"
        return f"锁屏失败或电脑不在线：{res.get('detail') or res}"

    if clean in _FAST_RESTART_REMOTE_PHRASES:
        res = await _tool_pc_restart_tailremote({})
        if res.get("restarted"):
            return "已重启 TailRemote 远控服务，7443 端口监听正常（0 Token）✅"
        if res.get("status") == "permission_required":
            return f"暂缺启停 TailRemote 权限：{res.get('detail')}"
        return f"重启远控失败或电脑不在线：{res.get('detail') or res}"

    if clean in _FAST_WINDOWS_PHRASES:
        res = await _tool_pc_list_windows({})
        wins = res.get("windows") or []
        if not wins:
            return f"未检测到可见窗口或电脑不在线（{res.get('detail', '无')}）。"
        lines = [f"- {w.get('title', '')[:45]} ({w.get('process', '')})" for w in wins[:12]]
        return f"当前电脑可见窗口（共 {len(wins)} 个，0 Token）：\n" + "\n".join(lines) + "\n提示：发「截屏 窗口名」即可只截该窗口。"

    win_shot_m = _FAST_WIN_SHOT_RE.match(clean)
    if win_shot_m:
        wquery = win_shot_m.group(1).strip()
        res = await _tool_pc_screenshot_to_wechat({"all_screens": False, "window_query": wquery, "analyze": False})
        if res.get("sent"):
            label = res.get("captured_window") or wquery
            return f"已截取窗口「{label}」（{res.get('dimensions', '')}）并发送原图到微信（0 Token）！"
        return f"指定窗口截屏失败：{res.get('detail') or res.get('reason') or res}"

    if clean in _FAST_ALIASES_PHRASES:
        res = await _tool_pc_manage_aliases({"action": "list"})
        aliases = res.get("aliases") or {}
        if not aliases:
            return f"暂无路径别名或电脑不在线（{res.get('detail', '无')}）。"
        lines = [f"- {k} → {v}" for k, v in aliases.items()]
        return f"常用目录别名本（共 {len(aliases)} 项，0 Token）：\n" + "\n".join(lines)

    if clean in _FAST_UNDO_PHRASES:
        res = await _tool_pc_undo_last_edit({})
        if res.get("status") == "empty":
            return res.get("detail") or "暂无可撤销的修改备份。"
        if res.get("status") == "approval_required":
            return f"上次修改涉及敏感/C盘路径，需动态码审批：{res.get('request_id')} {res.get('reason')}"
        if res.get("status") in ("ok", "restored"):
            return f"已一键撤销上次文件修改（0 Token）✅\n{res.get('restored_path') or res.get('original_path') or res.get('detail') or ''}".strip()
        return f"撤销失败或电脑不在线：{res.get('detail') or res}"

    if clean in _FAST_PROGRESS_PHRASES:
        t_res = await _call_pc_local_gateway("GET", "/api/v1/tasks", params={"limit": 8})
        p_res = await _call_pc_local_gateway("GET", "/api/v1/antigravity/pending")
        tasks = t_res.get("items") or []
        pendings = p_res.get("items") or []
        if not tasks and not pendings and t_res.get("status") == "error":
            return f"查看进度失败或电脑不在线：{t_res.get('detail') or t_res}"
        parts: list[str] = ["【后台任务与派活进度（0 Token）】"]
        if pendings:
            parts.append(f"⏳ 待你确认的 Antigravity 派活（{len(pendings)} 单）：")
            for p in pendings[:5]:
                parts.append(f"- {p['dispatch_id']} {p['title']} ({p['cwd']})")
            parts.append("  回复「确认派活 AGY-XXX」启动，或「取消派活」放弃。")
        if tasks:
            icon = {"running": "🏃", "succeeded": "✅", "failed": "❌", "stopped": "⏹️", "timeout": "⏰", "interrupted": "⚠️"}
            parts.append(f"📋 最近后台任务（运行中 {t_res.get('running_count', 0)} 个）：")
            for x in tasks[:6]:
                tag = "AGY" if x.get("kind") == "antigravity" else "CMD"
                el = f"{x.get('elapsed_sec')}s" if x.get("elapsed_sec") is not None else "-"
                parts.append(f"- {icon.get(x.get('status'), '•')} {x['task_id']} [{tag}|{x.get('status')}|{el}] {x.get('title', '')[:32]}")
            parts.append("提示：发「任务日志 TASK-XXX」看输出，「停止任务 TASK-XXX」终止。")
        else:
            parts.append("暂无后台任务记录。")
        return "\n".join(parts)

    m_tlog = _FAST_TASK_LOG_RE.match(clean)
    if m_tlog:
        tid = m_tlog.group(1).upper()
        res = await _call_pc_local_gateway("GET", f"/api/v1/tasks/{tid}", params={"tail_lines": 30})
        t = res.get("task")
        if not t:
            return f"未找到任务 {tid} 或电脑不在线：{res.get('detail') or res}"
        return (
            f"任务 {t['task_id']} [{t.get('kind')}|{t.get('status')}]（耗时 {t.get('elapsed_sec', '-')}s）\n"
            f"目录：{t.get('cwd')}\n"
            f"--- 末尾日志 ---\n{(t.get('log_tail') or '（暂无输出）')[:1200]}"
        )

    m_tstop = _FAST_TASK_STOP_RE.match(clean)
    if m_tstop:
        tid = m_tstop.group(1).upper()
        res = await _call_pc_local_gateway("POST", f"/api/v1/tasks/{tid}/stop")
        if res.get("stopped"):
            return f"已停止后台任务 {tid}（0 Token）⏹️"
        return f"停止任务 {tid}：{res.get('detail') or res.get('status') or res}"

    if clean.lower() in _FAST_AGY_STATUS_PHRASES:
        res = await _call_pc_local_gateway("GET", "/api/v1/antigravity/status")
        agy = res.get("antigravity") or {}
        if not agy and res.get("status") == "error":
            return f"查询 Antigravity 状态失败或电脑不在线：{res.get('detail') or res}"
        st_line = (
            f"已安装（{agy.get('version') or 'unknown'}）｜登录态：{'✅ 已登录' if agy.get('logged_in') else '⚠️ 未登录'}"
            if agy.get("installed")
            else "未安装"
        )
        pends = res.get("pending_dispatches") or []
        runs = res.get("running_tasks") or []
        lines = [
            "【Antigravity 本机派活状态（0 Token）】",
            f"agy CLI：{st_line}",
            f"待确认派活单：{len(pends)} 个｜运行中任务：{len(runs)} 个",
        ]
        if agy.get("setup_hint"):
            lines.append(f"提示：{agy['setup_hint']}")
        for p in pends[:3]:
            lines.append(f"- 待确认 {p['dispatch_id']}：{p['title']} ({p['cwd']})")
        return "\n".join(lines)

    m_agy_ok = _FAST_AGY_CONFIRM_RE.match(clean)
    if m_agy_ok:
        did = (m_agy_ok.group(1) or "").upper()
        res = await _call_pc_local_gateway(
            "POST",
            "/api/v1/antigravity/confirm",
            payload={"dispatch_id": did, "user_confirmed": True},
        )
        if res.get("status") == "started":
            return (
                f"🚀 已确认并启动本机 Antigravity！（0 Token）\n"
                f"派活单：{res.get('dispatch_id')}\n"
                f"后台任务：{res.get('task_id')}\n"
                f"项目目录：{res.get('cwd')}\n"
                f"完成后会自动发微信汇报结果，途中可发「进度」查看。"
            )
        return f"未能启动 Antigravity：{res.get('detail') or res}"

    m_agy_no = _FAST_AGY_CANCEL_RE.match(clean)
    if m_agy_no:
        did = (m_agy_no.group(1) or "").upper()
        res = await _call_pc_local_gateway("POST", "/api/v1/antigravity/cancel", payload={"dispatch_id": did})
        if res.get("cancelled"):
            return f"已取消待确认派活单 {res.get('dispatch_id')}（{res.get('title')}）（0 Token）。"
        return res.get("detail") or f"派活单状态：{res.get('status')}"

    if clean in _FAST_SAVE_INBOX_PHRASES:
        ctx_tok = _CURRENT_USER_ID.set(user_id)
        try:
            res = await _tool_pc_save_recent_wechat_file({"target_dir": r"D:\Inbox"})
        finally:
            _CURRENT_USER_ID.reset(ctx_tok)
        if res.get("status") == "ok":
            return f"已存入电脑 D 盘收件箱（0 Token）：\n{res.get('saved_path')}（{res.get('size_bytes')} bytes）"
        if res.get("status") == "approval_required":
            return f"目标目录需审批：{res.get('request_id')} {res.get('reason')}"
        return f"存入电脑失败：{res.get('detail') or res}"

    if clean in _FAST_JOBS_PHRASES:
        jobs = hub_store.list_scheduled_jobs(user_id, include_disabled=True)
        if not jobs:
            return "当前暂无定时任务。可以直接发「10分钟后提醒我喝水」或「每天9点半发我睡眠报告」。"
        lines = [
            f"- {j['id']} [{'启用' if j['enabled'] else '停用'}|{j['schedule_type']}|{j['action_type']}] {j['title']} -> 下次: {j['next_run_at']}"
            for j in jobs[:15]
        ]
        return "定时任务列表（0 Token）：\n" + "\n".join(lines)

    m_job = _JOB_CTRL_RE.match(clean)
    if m_job:
        verb, jid = m_job.group(1), m_job.group(2)
        mode = "delete" if verb in {"取消任务", "删除任务"} else ("pause" if verb == "暂停任务" else "resume")
        res = hub_store.update_scheduled_job(user_id, jid, mode=mode)
        if not res.get("ok"):
            return f"操作失败：{res.get('reason')}"
        return f"已{verb[:2]}任务 {res['id']}（{res['title']}）。"

    m_cd = _COUNTDOWN_RE.match(clean)
    if m_cd:
        num = float(m_cd.group(1))
        unit = m_cd.group(2)
        msg = m_cd.group(3).strip()
        mult = 1.0 if unit.startswith("秒") else (60.0 if unit.startswith("分") else 3600.0)
        job = hub_store.add_scheduled_job(
            user_id=user_id,
            title=msg[:40],
            schedule_type="once",
            action_type="reminder",
            payload=msg,
            delay_seconds=num * mult,
        )
        return f"已设好倒计时提醒（0 Token）：{job['id']}\n内容：{msg}\n触发时间：{job['next_run_at']}"

    if clean in _FAST_MEMORY_PHRASES:
        mems = hub_store.list_memories(user_id)
        if not mems:
            return "长期记忆本暂无条目。发「记住 我习惯用 VS Code」即可存入。"
        lines = [f"#{m['id']} [{m['category']}] {m['content']}" for m in mems[:20]]
        return f"长期个人记忆本（共 {len(mems)} 条）：\n" + "\n".join(lines)

    m_mem_del = _MEM_DEL_RE.match(clean)
    if m_mem_del and not clean.endswith(("?", "？")):
        arg = m_mem_del.group(1).strip()
        res = hub_store.delete_memory(user_id, mem_id=int(arg) if arg.isdigit() else None, keyword=None if arg.isdigit() else arg)
        return f"已清理 {res.get('deleted', 0)} 条长期记忆。"

    m_mem_add = _MEM_ADD_RE.match(clean)
    if m_mem_add and not clean.endswith(("?", "？", "吗", "呢")) and "并且" not in clean and "顺便" not in clean:
        item = hub_store.add_memory(user_id, m_mem_add.group(1).strip())
        return f"已记住并写入长期记忆本（0 Token）：#{item['id']} {item['content']}"

    if clean in _FAST_TODO_PHRASES:
        todos = hub_store.list_todos(user_id, include_done=False)
        if not todos:
            return "当前没有未完成待办。发「添加待办 xxx」即可新增（0 Token）。"
        lines = [f"#{t['id']} {t['content']}" + (f" ({t['due_hint']})" if t['due_hint'] else "") for t in todos]
        return f"未完成待办（{len(todos)} 项，0 Token）：\n" + "\n".join(lines)

    m_todo_add = _TODO_ADD_RE.match(clean)
    if m_todo_add:
        t = hub_store.add_todo(user_id, m_todo_add.group(1).strip())
        return f"已添待办（0 Token）：#{t['id']} {t['content']}\n完成后发「完成待办 {t['id']}」即可。"

    m_todo_done = _TODO_DONE_RE.match(clean)
    if m_todo_done:
        arg = m_todo_done.group(1).strip()
        res = hub_store.complete_todo(user_id, todo_id=int(arg) if arg.isdigit() else None, keyword=None if arg.isdigit() else arg)
        if res.get("completed"):
            return f"待办 #{res['todo_id']} 已标为完成（0 Token）！"
        return "未找到匹配的未完成待办。"

    if clean in _FAST_EXPENSE_PERIODS:
        s = hub_store.get_expense_summary(user_id, period=_FAST_EXPENSE_PERIODS[clean])
        cats = " | ".join(f"{k} ¥{v:.2f}" for k, v in s["by_category"].items()) or "暂无分类明细"
        rec = "\n".join(f"- #{x['id']} [{x['category']}] ¥{x['amount']:.2f} {x['note']}" for x in s["recent"][:5])
        return f"{s['label']}账单（0 Token，{s['count']} 笔，合计 ¥{s['total']:.2f}）\n分类：{cats}" + (f"\n最近记录：\n{rec}" if rec else "")

    m_exp1 = _EXP_NUM_FIRST_RE.match(clean)
    m_exp2 = _EXP_NOTE_FIRST_RE.match(clean)
    if m_exp1 or m_exp2:
        amt = float(m_exp1.group(1) if m_exp1 else m_exp2.group(2))
        note = (m_exp1.group(2) if m_exp1 else m_exp2.group(1)).strip()
        e = hub_store.add_expense(user_id, amt, note)
        month_s = hub_store.get_expense_summary(user_id, "month")
        return f"已记账（0 Token）：#{e['id']} [{e['category']}] ¥{e['amount']:.2f} {e['note']}\n本月累计：¥{month_s['total']:.2f}（{month_s['count']} 笔）"

    if clean in {"英语打卡", "打卡 完整", "打卡完整", "英语完整打卡"}:
        r = english_coach.record_checkin(user_id, mode="full")
        up_tag = "（已由今日保底升级为完整版 🎉）" if r.get("upgraded") else ""
        return (
            f"✅ 英语完整版打卡成功（0 Token，{r['minutes']} 分钟）{up_tag}\n"
            f"• 进度：Day {min(r['day_num'], 180)} / 180（{r['stage_name']}）\n"
            f"• 连续不断链：{r['streak']} 天｜累计 {r['total_days']} 天（{r['total_hours']} 小时）"
        )

    if clean in {"英语保底", "打卡 保底", "打卡保底", "英语保底打卡"}:
        r = english_coach.record_checkin(user_id, mode="fallback")
        if r.get("already_checked") and r.get("mode") == "full":
            return f"你今天已经完成 70 分钟完整版打卡啦（已保留完整记录）。当前连续不断链：{r['streak']} 天！"
        return (
            f"🛡️ 英语 15 分钟保底打卡成功（0 Token，不断链胜利！）\n"
            f"• 进度：Day {min(r['day_num'], 180)} / 180（{r['stage_name']}）\n"
            f"• 连续不断链：{r['streak']} 天｜累计 {r['total_days']} 天（{r['total_hours']} 小时）\n"
            f"（如果待会儿精力恢复想补全，发「英语打卡」即可自动升级为 70 分钟）"
        )

    if clean in {"英语进度", "英语统计", "学习进度"}:
        return english_coach.get_progress_report(user_id)["summary_text"]

    if clean in {"今日英语", "今天英语"}:
        pack = await english_coach.build_daily_news_pack(call_blog_kb_fn=_call_blog_kb)
        return pack["text"]

    if clean in {"英语复习", "复习英语"}:
        rev = await english_coach.build_ebbinghaus_review(_call_blog_kb)
        return rev["text"]

    if clean in {"暂停英语", "停止英语提醒", "关闭英语"}:
        english_coach.set_config({"enabled": False})
        return "已暂停 180 天英语自动推送（0 Token）。随时发送「恢复英语」即可重新开启。"

    if clean in {"恢复英语", "开启英语", "打开英语"}:
        res = english_coach.set_config({"enabled": True})
        c = res["config"]
        return f"已恢复 180 天英语自动推送（0 Token）：{c['review_time']} 复习｜{c['news_time']} 语料｜{c['remind_time']} 保底提醒。"

    if clean in {"邮件", "查邮件", "最近邮件", "邮箱"}:
        return proactive_brain.format_recent_emails_text(limit=8)

    if clean in {"雷达", "关注雷达", "个人画像", "主动巡检"}:
        return proactive_brain.format_radar_status_text()

    if clean in {"暂停主动巡检", "关闭主动巡检"}:
        proactive_brain.set_config({"enabled": False})
        return "已暂停自主心跳与主动雷达巡检（0 Token）。重要邮件即时提醒不受影响，发「恢复主动巡检」可重新开启。"

    if clean in {"恢复主动巡检", "开启主动巡检"}:
        res = proactive_brain.set_config({"enabled": True})
        return f"已恢复自主心跳与主动雷达巡检（0 Token，时段：{res['config'].get('heartbeat_slots', '')}）。"

    memo_text = extract_fast_memo_text(clean)
    if memo_text:
        res = await _tool_create_memo({"content": memo_text, "visibility": "public"})
        if res.get("id") or res.get("memo"):
            memo_obj = res.get("memo") if isinstance(res.get("memo"), dict) else res
            tags = " ".join(f"#{t}" for t in (memo_obj.get("tags") or []))
            return f"已存入博客随手记（0 Token 极速模式）！\nID: {memo_obj.get('id', res.get('id'))} {tags}\n内容：{memo_text[:120]}\n主页 /memos/ 已同步，Muse 随时可整理。"
        return f"写入随手记失败：{res}"

    return None


# -------------------- 模式 B：DeepSeek Function Calling 自然语言助理 --------------------

_PRO_MODE_RE = re.compile(r"^(?:深度思考|深度|pro)(?:\s*[:：,，]\s*|\s+)(.+)$", re.I | re.S)


def _tool_progress_label(fn_name: str) -> str:
    if fn_name in {"web_search", "fetch_webpage"}:
        return "🔍 正在联网检索资料…"
    if fn_name in {"pc_propose_antigravity_task", "pc_confirm_antigravity_task", "pc_cancel_antigravity_task", "pc_antigravity_status"}:
        return "🤖 正在处理 Antigravity 派活状态…"
    if fn_name in {"pc_start_background_task", "pc_list_background_tasks", "pc_get_task_log", "pc_stop_background_task"}:
        return "⏳ 正在管理电脑后台任务…"
    if fn_name.startswith("pc_"):
        return "💻 正在连接 Windows 电脑执行操作…"
    if fn_name in {
        "search_knowledge_base",
        "read_kb_page",
        "list_memos",
        "create_memo",
        "archive_memos",
        "list_blog_articles",
        "publish_blog_article",
    }:
        return "📚 正在检索/整理博客知识库…"
    if fn_name == "get_health_summary":
        return "⌚ 正在读取三星健康数据…"
    if fn_name == "get_server_and_pc_status":
        return "🖥️ 正在检测阿里云与电脑状态…"
    if fn_name in {"manage_schedule", "manage_memory", "manage_todo", "manage_expense"}:
        return "📝 正在处理个人事务记录…"
    if fn_name == "manage_english_study":
        return "🎓 正在处理英语学习计划…"
    if fn_name == "query_emails":
        return "📧 正在检索已同步的 Gmail 邮件…"
    if fn_name == "manage_proactive_radar":
        return "📡 正在管理个人画像与关注雷达…"
    return "⚙️ 正在调用工具处理…"


async def _run_deepseek_agent(
    user_id: str,
    text: str,
    use_pro: bool = False,
    on_chunk: Callable[[str], Awaitable[None]] | None = None,
) -> str:
    api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    base_url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
    if use_pro:
        model = os.getenv("DEEPSEEK_PRO_MODEL", "deepseek-v4-pro").strip() or "deepseek-v4-pro"
        max_tokens = 2400
        req_timeout = 90.0
    else:
        model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip() or "deepseek-chat"
        max_tokens = 1500
        req_timeout = 60.0
    if not api_key:
        msg = "尚未配置 DEEPSEEK_API_KEY，暂时只能使用「状态 / 睡眠 / 健康 / 随手记 内容 / 日志 / 帮助」零费用快捷指令。"
        if on_chunk is not None:
            await on_chunk(msg)
        return msg

    # 30分钟滑动窗口、最多6条历史；system 完全静态不变以命中 DeepSeek 前缀缓存
    ctx_token = _CURRENT_USER_ID.set(user_id)
    proposed_token = _PROPOSED_DISPATCHES_THIS_TURN.set(set())
    history = _load_recent_history(user_id, limit=6, max_age_seconds=1800)
    now_str = datetime.now(timezone.utc).astimezone(hub_store.TZ_SH).strftime("%Y-%m-%d %H:%M")
    mem_summary = hub_store.get_compact_memory_summary(user_id, max_chars=450)
    tail_meta = f"[北京时间 {now_str}]"
    if mem_summary:
        tail_meta = f"[长期记忆: {mem_summary}]\n{tail_meta}"
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        *history,
        {"role": "user", "content": f"{text}\n{tail_meta}"},
    ]

    final_reply = ""
    total_hit = 0
    total_miss = 0
    total_out = 0

    stream_state: dict[str, Any] = {
        "any_emitted": False,
        "first_content": True,
        "last_send_ts": 0.0,
        "tool_hints": 0,
        "last_hint": "",
        "content_sent": False,
    }

    async def _emit(chunk_text: str, is_hint: bool = False) -> None:
        cleaned = (chunk_text or "").strip()
        if on_chunk is None or not cleaned:
            return
        if not is_hint:
            if use_pro and stream_state["first_content"]:
                cleaned = f"[Pro深度模式]\n{cleaned}"
            stream_state["first_content"] = False
            stream_state["content_sent"] = True
        stream_state["any_emitted"] = True
        stream_state["last_send_ts"] = time.monotonic()
        await on_chunk(cleaned)

    async def _delayed_thinking_hint() -> None:
        try:
            await asyncio.sleep(2.2)
            if not stream_state["any_emitted"]:
                hint = "🧠 正在开启 V4-Pro 深度思考，请稍候…" if use_pro else "⏳ 正在思考处理中…"
                stream_state["last_hint"] = hint
                await _emit(hint, is_hint=True)
        except asyncio.CancelledError:
            pass

    hint_task: asyncio.Task[None] | None = (
        asyncio.create_task(_delayed_thinking_hint()) if on_chunk is not None else None
    )

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(req_timeout, connect=10.0)) as client:
            for _ in range(6):
                content_parts: list[str] = []
                reasoning_parts: list[str] = []
                tool_calls_map: dict[int, dict[str, Any]] = {}
                pending_buf = ""

                async with client.stream(
                    "POST",
                    f"{base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "messages": messages,
                        "tools": TOOLS_SCHEMA,
                        "tool_choice": "auto",
                        "temperature": 0.3,
                        "max_tokens": max_tokens,
                        "stream": True,
                        "stream_options": {"include_usage": True},
                    },
                ) as resp:
                    if resp.status_code != 200:
                        err_body = (await resp.aread()).decode("utf-8", errors="replace")
                        err_msg = f"DeepSeek 接口返回异常 (HTTP {resp.status_code}): {err_body[:200]}"
                        await _emit(err_msg, is_hint=False)
                        return err_msg

                    async for raw_line in resp.aiter_lines():
                        line = raw_line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except Exception:
                            continue

                        usage = chunk.get("usage")
                        if isinstance(usage, dict):
                            total_hit += int(usage.get("prompt_cache_hit_tokens", 0))
                            total_miss += int(usage.get("prompt_cache_miss_tokens", 0))
                            total_out += int(usage.get("completion_tokens", 0))

                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}

                        r_piece = delta.get("reasoning_content")
                        if isinstance(r_piece, str) and r_piece:
                            reasoning_parts.append(r_piece)

                        for tc_delta in delta.get("tool_calls") or []:
                            idx = int(tc_delta.get("index", 0))
                            entry = tool_calls_map.setdefault(
                                idx,
                                {
                                    "id": "",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                },
                            )
                            if tc_delta.get("id"):
                                entry["id"] = tc_delta["id"]
                            if tc_delta.get("type"):
                                entry["type"] = tc_delta["type"]
                            fn_delta = tc_delta.get("function") or {}
                            if fn_delta.get("name"):
                                entry["function"]["name"] += fn_delta["name"]
                            if fn_delta.get("arguments"):
                                entry["function"]["arguments"] += fn_delta["arguments"]

                        c_piece = delta.get("content")
                        if isinstance(c_piece, str) and c_piece:
                            content_parts.append(c_piece)
                            if on_chunk is not None and not tool_calls_map:
                                pending_buf += c_piece
                                stripped_buf = pending_buf.strip()
                                in_code_fence = (pending_buf.count("```") % 2) != 0
                                elapsed = time.monotonic() - float(stream_state["last_send_ts"])
                                if (
                                    not in_code_fence
                                    and stripped_buf
                                    and elapsed >= 1.5
                                    and (
                                        (len(stripped_buf) >= 180 and pending_buf.endswith("\n\n"))
                                        or (len(stripped_buf) >= 360 and pending_buf.endswith("\n"))
                                    )
                                ):
                                    if hint_task and not hint_task.done():
                                        hint_task.cancel()
                                    await _emit(stripped_buf, is_hint=False)
                                    pending_buf = ""

                tool_calls = [tool_calls_map[k] for k in sorted(tool_calls_map)]
                full_round_text = "".join(content_parts).strip()

                if not tool_calls:
                    final_reply = full_round_text or "处理完成。"
                    if on_chunk is not None:
                        if hint_task and not hint_task.done():
                            hint_task.cancel()
                        tail_out = pending_buf.strip()
                        if tail_out:
                            await _emit(tail_out, is_hint=False)
                        elif not stream_state["content_sent"]:
                            await _emit(final_reply, is_hint=False)
                    break

                # 本轮需要调工具：清掉可能仅作过渡的缓冲，发送精简工具状态提示（最多 2 次）
                pending_buf = ""
                if on_chunk is not None and stream_state["tool_hints"] < 2:
                    label = _tool_progress_label(tool_calls[0]["function"]["name"])
                    elapsed = time.monotonic() - float(stream_state["last_send_ts"])
                    if label != stream_state["last_hint"] and (not stream_state["any_emitted"] or elapsed >= 1.5):
                        if hint_task and not hint_task.done():
                            hint_task.cancel()
                        stream_state["tool_hints"] += 1
                        stream_state["last_hint"] = label
                        await _emit(label, is_hint=True)

                assistant_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": full_round_text or None,
                    "tool_calls": tool_calls,
                }
                if reasoning_parts:
                    assistant_msg["reasoning_content"] = "".join(reasoning_parts)
                messages.append(assistant_msg)

                for tc in tool_calls:
                    fn_name = tc["function"]["name"]
                    try:
                        fn_args = json.loads(tc["function"].get("arguments") or "{}")
                    except Exception:
                        fn_args = {}
                    handler = TOOL_HANDLERS.get(fn_name)
                    if handler:
                        try:
                            tool_res = await handler(fn_args)
                        except Exception as exc:
                            tool_res = {"status": "error", "detail": str(exc)}
                    else:
                        tool_res = {"status": "error", "detail": f"未知工具: {fn_name}"}

                    serialized = json.dumps(tool_res, ensure_ascii=False)
                    if len(serialized) > 4000:
                        serialized = serialized[:4000] + '... [已截断]"}'
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": serialized,
                        }
                    )

            # 若连续 6 轮工具调用仍未直接吐出最终总结，强制关闭 tool_choice 走最终汇总（保留前缀缓存）
            if not final_reply:
                messages.append(
                    {
                        "role": "user",
                        "content": "请停止继续调用工具，直接根据上面已检索到的知识库或工具结果给用户做出清晰完整的中文总结。",
                    }
                )
                pending_buf = ""
                sum_parts: list[str] = []
                async with client.stream(
                    "POST",
                    f"{base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "messages": messages,
                        "tools": TOOLS_SCHEMA,
                        "tool_choice": "none",
                        "temperature": 0.3,
                        "max_tokens": max_tokens,
                        "stream": True,
                        "stream_options": {"include_usage": True},
                    },
                ) as resp:
                    if resp.status_code == 200:
                        async for raw_line in resp.aiter_lines():
                            line = raw_line.strip()
                            if not line or not line.startswith("data:"):
                                continue
                            data_str = line[5:].strip()
                            if data_str == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data_str)
                            except Exception:
                                continue
                            usage = chunk.get("usage")
                            if isinstance(usage, dict):
                                total_hit += int(usage.get("prompt_cache_hit_tokens", 0))
                                total_miss += int(usage.get("prompt_cache_miss_tokens", 0))
                                total_out += int(usage.get("completion_tokens", 0))
                            choices = chunk.get("choices") or []
                            if not choices:
                                continue
                            c_piece = (choices[0].get("delta") or {}).get("content")
                            if isinstance(c_piece, str) and c_piece:
                                sum_parts.append(c_piece)
                                if on_chunk is not None:
                                    pending_buf += c_piece
                                    stripped_buf = pending_buf.strip()
                                    in_code_fence = (pending_buf.count("```") % 2) != 0
                                    elapsed = time.monotonic() - float(stream_state["last_send_ts"])
                                    if (
                                        not in_code_fence
                                        and stripped_buf
                                        and elapsed >= 1.5
                                        and (
                                            (len(stripped_buf) >= 180 and pending_buf.endswith("\n\n"))
                                            or (len(stripped_buf) >= 360 and pending_buf.endswith("\n"))
                                        )
                                    ):
                                        if hint_task and not hint_task.done():
                                            hint_task.cancel()
                                        await _emit(stripped_buf, is_hint=False)
                                        pending_buf = ""
                final_reply = "".join(sum_parts).strip()
                if final_reply and on_chunk is not None:
                    if hint_task and not hint_task.done():
                        hint_task.cancel()
                    tail_out = pending_buf.strip()
                    if tail_out:
                        await _emit(tail_out, is_hint=False)
                    elif not stream_state["content_sent"]:
                        await _emit(final_reply, is_hint=False)
    finally:
        if hint_task and not hint_task.done():
            hint_task.cancel()
            try:
                await hint_task
            except asyncio.CancelledError:
                pass
        _CURRENT_USER_ID.reset(ctx_token)
        _PROPOSED_DISPATCHES_THIS_TURN.reset(proposed_token)

    logger.info(
        "DeepSeek usage user=%s model=%s cache_hit=%d cache_miss=%d completion=%d",
        user_id,
        model,
        total_hit,
        total_miss,
        total_out,
    )

    if not final_reply:
        final_reply = "本次操作步骤较多，已完成前置调用但未生成最终总结，请回复「日志」或追问查看进度。"
        if on_chunk is not None and not stream_state["content_sent"]:
            await _emit(final_reply, is_hint=False)

    _append_history(user_id, "user", text)
    _append_history(user_id, "assistant", final_reply)
    return f"[Pro深度模式]\n{final_reply}" if use_pro else final_reply


async def process_incoming_text(
    user_id: str,
    text: str,
    on_chunk: Callable[[str], Awaitable[None]] | None = None,
) -> str:
    """统一文本处理引擎：支持流式逐段输出与一次性返回（供定时任务复用）。"""
    clean = (text or "").strip()
    m_pro = _PRO_MODE_RE.match(clean)
    if m_pro:
        pro_query = m_pro.group(1).strip()
        return await _run_deepseek_agent(user_id, pro_query, use_pro=True, on_chunk=on_chunk)

    fast_reply = await _try_fast_command(user_id, text)
    if fast_reply is not None:
        if on_chunk is not None:
            await on_chunk(fast_reply)
        return fast_reply

    return await _run_deepseek_agent(user_id, text, on_chunk=on_chunk)


async def _process_user_message(user_id: str, text: str) -> None:
    emitted: list[str] = []

    async def _push_bubble(chunk: str) -> None:
        emitted.append(chunk)
        await asyncio.to_thread(send_wechat_notification, "", chunk, user_id)

    try:
        reply = await process_incoming_text(user_id, text, on_chunk=_push_bubble)
        if not emitted and reply:
            await asyncio.to_thread(send_wechat_notification, "", reply, user_id)
    except Exception as exc:
        logger.exception("Error processing WeCom message from %s", user_id)
        try:
            await asyncio.to_thread(send_wechat_notification, "微信助理处理异常", str(exc)[:400], user_id)
        except Exception:
            pass


async def _run_local_ocr(img_bytes: bytes) -> str:
    MEDIA_TMP_DIR.mkdir(parents=True, exist_ok=True)
    tmp_file = MEDIA_TMP_DIR / f"ocr_{uuid.uuid4().hex}.img"
    try:
        tmp_file.write_bytes(img_bytes)
        proc = await asyncio.create_subprocess_exec(
            "tesseract",
            str(tmp_file),
            "stdout",
            "-l",
            "chi_sim+eng",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=25.0)
        return out_b.decode("utf-8", errors="replace").strip()
    finally:
        try:
            tmp_file.unlink(missing_ok=True)
        except OSError:
            pass


async def _call_vision_api_optional(img_bytes: bytes, mime_type: str) -> str:
    v_key = os.getenv("VISION_API_KEY", "").strip()
    v_base = os.getenv("VISION_API_BASE", "").strip().rstrip("/")
    v_model = os.getenv("VISION_MODEL", "").strip()

    # 若未单独配置视觉模型，默认直接复用 DEEPSEEK_API_KEY (DeepSeek-V4.1-Flash 原生支持多模态识图)
    if not (v_key and v_base and v_model):
        reuse_ds = os.getenv("VISION_REUSE_DEEPSEEK", "true").strip().lower() not in {"0", "false", "no"}
        ds_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
        if reuse_ds and ds_key:
            v_key = ds_key
            v_base = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
            v_model = v_model or os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip() or "deepseek-chat"
        else:
            return ""

    b64 = base64.b64encode(img_bytes).decode("ascii")
    data_url = f"data:{mime_type or 'image/jpeg'};base64,{b64}"
    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(
            f"{v_base}/chat/completions",
            headers={"Authorization": f"Bearer {v_key}", "Content-Type": "application/json"},
            json={
                "model": v_model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "请用精简中文完整提取并描述这张图片里的画面内容、关键文字、金额或报错细节，以便个人助手继续处理。"},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    }
                ],
                "max_tokens": 500,
            },
        )
    if resp.status_code != 200:
        return ""
    return ((resp.json().get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()


async def _process_image_message(user_id: str, media_id: str) -> None:
    try:
        img_bytes, _fname, ctype = await asyncio.to_thread(download_wecom_media, media_id)
        vision_text = ""
        try:
            vision_text = await _call_vision_api_optional(img_bytes, ctype)
        except Exception:
            vision_text = ""

        if vision_text:
            prompt = f"用户发来一张图片，视觉模型识别描述如下：\n{vision_text[:2500]}\n请结合图片内容帮用户总结要点、解答问题或按需记账/记待办/记随手记。"
            ai_reply = await _run_deepseek_agent(user_id, prompt)
            await asyncio.to_thread(send_wechat_notification, "", ai_reply, user_id)
            return

        ocr_text = await _run_local_ocr(img_bytes)
        cleaned = re.sub(r"\s+", " ", ocr_text).strip()
        if len(cleaned) < 3:
            await asyncio.to_thread(
                send_wechat_notification,
                "",
                "收到图片，但本地 OCR 未提取到清晰文字（如需纯画面看图理解，后续可在网关配置 VISION_API_KEY）。你可以直接发文字告诉我怎么处理。",
                user_id,
            )
            return

        prompt = f"用户发送了一张图片，服务器本地 OCR 提取到的文字如下：\n{ocr_text[:2500]}\n请根据提取到的文字帮用户总结关键信息、解答报错或按内容给出建议（暂不要擅自写入网站，除非文字中明确像待办/报错需要回复给用户确认）。"
        ai_reply = await _run_deepseek_agent(user_id, prompt)
        await asyncio.to_thread(send_wechat_notification, "", f"【图片 OCR 提取】\n{ocr_text[:180]}\n\n{ai_reply}", user_id)
    except Exception as exc:
        logger.exception("Image processing failed")
        await asyncio.to_thread(send_wechat_notification, "图片解析异常", str(exc)[:300], user_id)


def _resolve_ffmpeg_exe() -> str:
    sys_bin = shutil.which("ffmpeg")
    if sys_bin:
        return sys_bin
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return ""


async def _transcode_audio_to_wav(audio_bytes: bytes, orig_filename: str) -> tuple[bytes, str, str]:
    """将企业微信 .amr 等语音流转码为 16kHz 单声道 WAV，提高 ASR 兼容性。"""
    ext = Path(orig_filename or "voice.amr").suffix.lower() or ".amr"
    if ext == ".wav":
        return audio_bytes, orig_filename or "voice.wav", "audio/wav"

    ffmpeg_exe = _resolve_ffmpeg_exe()
    if not ffmpeg_exe:
        return audio_bytes, orig_filename or f"voice{ext}", "audio/amr"

    MEDIA_TMP_DIR.mkdir(parents=True, exist_ok=True)
    uid_hex = uuid.uuid4().hex
    in_path = MEDIA_TMP_DIR / f"asr_{uid_hex}{ext}"
    out_path = MEDIA_TMP_DIR / f"asr_{uid_hex}.wav"
    try:
        in_path.write_bytes(audio_bytes)
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_exe,
            "-y",
            "-i",
            str(in_path),
            "-ar",
            "16000",
            "-ac",
            "1",
            "-f",
            "wav",
            str(out_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=20.0)
        if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 44:
            return out_path.read_bytes(), f"{Path(orig_filename or 'voice').stem}.wav", "audio/wav"
        logger.warning("ffmpeg transcode failed rc=%s: %s", proc.returncode, stderr_b.decode("utf-8", "replace")[:200])
    except Exception as exc:
        logger.warning("Audio transcode exception: %s", exc)
    finally:
        in_path.unlink(missing_ok=True)
        out_path.unlink(missing_ok=True)

    return audio_bytes, orig_filename or f"voice{ext}", "audio/amr"


async def _process_voice_fallback(user_id: str, media_id: str) -> None:
    asr_key = os.getenv("ASR_API_KEY", "").strip()
    asr_base = os.getenv("ASR_API_BASE", "https://api.siliconflow.cn/v1").strip().rstrip("/")
    asr_model = os.getenv("ASR_MODEL", "FunAudioLLM/SenseVoiceSmall").strip() or "FunAudioLLM/SenseVoiceSmall"
    if not (asr_key and media_id):
        await asyncio.to_thread(
            send_wechat_notification,
            "",
            "收到语音条，但网关尚未配置 ASR_API_KEY，暂无法自动识别；你可按住说话上滑先「转文字」后发送。",
            user_id,
            False,
        )
        return

    try:
        audio_bytes, fname, _ctype = await asyncio.to_thread(download_wecom_media, media_id)
        wav_bytes, up_name, up_mime = await _transcode_audio_to_wav(audio_bytes, fname or "voice.amr")
        async with httpx.AsyncClient(timeout=45.0) as client:
            r = await client.post(
                f"{asr_base}/audio/transcriptions",
                headers={"Authorization": f"Bearer {asr_key}"},
                data={"model": asr_model},
                files={"file": (up_name, wav_bytes, up_mime)},
            )
        if r.status_code != 200:
            logger.warning("ASR HTTP %s: %s", r.status_code, r.text[:200])
            await asyncio.to_thread(
                send_wechat_notification,
                "语音识别异常",
                f"ASR 服务返回 HTTP {r.status_code}，请稍后再试或直接发送文字。",
                user_id,
                False,
            )
            return

        text = (r.json().get("text") or "").strip()
        if not text:
            await asyncio.to_thread(
                send_wechat_notification,
                "",
                "收到语音条，但未识别出有效说话内容，请靠近麦克风重试或发送文字。",
                user_id,
                False,
            )
            return

        await asyncio.to_thread(send_wechat_notification, "", f"🎙️ 语音识别：「{text}」", user_id, False)
        await _process_user_message(user_id, text)
    except Exception as exc:
        logger.warning("Optional ASR failed: %s", exc)
        await asyncio.to_thread(
            send_wechat_notification,
            "语音处理异常",
            f"{str(exc)[:200]}",
            user_id,
            False,
        )


async def _execute_due_job(job: dict[str, Any]) -> None:
    uid = job["user_id"]
    atype = job["action_type"]
    title = job["title"]
    payload = job["payload"]
    try:
        if atype == "reminder":
            await asyncio.to_thread(send_wechat_notification, f"⏰ 定时提醒｜{title}", payload, uid)
        elif atype == "fast_cmd":
            cmd_text = payload if payload in (_FAST_STATUS_PHRASES | _FAST_HEALTH_PHRASES | _FAST_LOG_PHRASES) else "状态"
            reply = await _try_fast_command(uid, cmd_text)
            await asyncio.to_thread(send_wechat_notification, f"⏰ 定时巡检｜{title}", reply or "已执行", uid)
        elif atype == "ai_prompt":
            ai_reply = await _run_deepseek_agent(uid, payload)
            await asyncio.to_thread(send_wechat_notification, f"⏰ 定时 AI 任务｜{title}", ai_reply, uid)
    except Exception as exc:
        logger.exception("Scheduled job %s failed: %s", job.get("id"), exc)


async def scheduler_loop(stop_event: asyncio.Event) -> None:
    hub_store.init_hub_db()
    english_coach.init_english_db()
    proactive_brain.init_proactive_db()
    while not stop_event.is_set():
        try:
            due = await asyncio.to_thread(hub_store.claim_due_jobs)
            for job in due:
                asyncio.create_task(_execute_due_job(job))
            await english_coach.tick_english_schedules(send_wechat_notification, _call_blog_kb)
            await proactive_brain.tick_proactive_brain(send_wechat_notification, _tool_get_health)
        except Exception:
            logger.exception("scheduler_loop tick failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=20.0)
        except asyncio.TimeoutError:
            pass


async def health_guardian_loop(stop_event: asyncio.Event) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=25.0)
        return
    except asyncio.TimeoutError:
        pass

    while not stop_event.is_set():
        try:
            srv = await _call_pc_local_gateway("GET", "/api/v1/server/status")
            svcs = srv.get("services") or {}
            bad = [k for k, v in svcs.items() if v != "active"]
            if bad:
                key = "srv_down:" + ",".join(sorted(bad))
                if hub_store.should_send_alert(key, cooldown_seconds=21600):
                    await asyncio.to_thread(
                        send_wechat_notification,
                        "⚠️ 阿里云服务异常告警",
                        f"检测到以下守护服务未处于 active 状态：{', '.join(bad)}\n建议回复「状态」或登录服务器排查。",
                    )
                    hub_store.mark_alert_sent(key, ",".join(bad))
            else:
                # 全部恢复时重置常见告警窗口
                pass

            disk = srv.get("disk_root") or {}
            used_pct = float(disk.get("used_percent") or 0)
            if used_pct >= 88.0:
                if hub_store.should_send_alert("disk_high", cooldown_seconds=21600):
                    await asyncio.to_thread(
                        send_wechat_notification,
                        "⚠️ 阿里云磁盘空间告警",
                        f"系统根分区已用 {used_pct}%（剩余 {disk.get('free_gb', '?')} GB），建议及时清理日志或无用镜像。",
                    )
                    hub_store.mark_alert_sent("disk_high", f"{used_pct}%")
            else:
                hub_store.clear_alert_throttle("disk_high")

            mem_info = srv.get("memory_mb") or {}
            avail_mb = float(mem_info.get("available") or 9999)
            if avail_mb < 120.0:
                if hub_store.should_send_alert("ram_low", cooldown_seconds=21600):
                    await asyncio.to_thread(
                        send_wechat_notification,
                        "⚠️ 阿里云内存吃紧告警",
                        f"当前可用内存仅剩 {avail_mb:.0f} MB，请检查高占用进程。",
                    )
                    hub_store.mark_alert_sent("ram_low", f"{avail_mb}MB")
            else:
                hub_store.clear_alert_throttle("ram_low")

            # 每日 11:00 后巡检最近两天是否完全没有三星健康数据
            now_dt = hub_store.now_sh()
            if now_dt.hour >= 11:
                h_data = await _tool_get_health({"days": 2})
                days_list = _extract_shealth_summaries(h_data)
                dates = {d.get("local_date") or d.get("date") for d in days_list if isinstance(d, dict)}
                today_s = now_dt.strftime("%Y-%m-%d")
                yest_s = (now_dt - timedelta(days=1)).strftime("%Y-%m-%d")
                if not ({today_s, yest_s} & dates) and h_data.get("status") != "error":
                    if hub_store.should_send_alert("shealth_stale", cooldown_seconds=43200):
                        await asyncio.to_thread(
                            send_wechat_notification,
                            "⌚ 三星健康同步提醒",
                            "今天已过 11:00，最近 2 天暂未检测到三星健康同步记录，可以检查手机端同步 App 是否保活正常。",
                        )
                        hub_store.mark_alert_sent("shealth_stale", today_s)
                elif dates:
                    hub_store.clear_alert_throttle("shealth_stale")
        except Exception:
            logger.exception("health_guardian_loop tick failed")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=1800.0)
        except asyncio.TimeoutError:
            pass


async def _process_file_message(user_id: str, media_id: str, hinted_name: str = "") -> None:
    try:
        file_bytes, dl_name, ctype = await asyncio.to_thread(download_wecom_media, media_id)
        filename = (hinted_name or "").strip() or (dl_name if dl_name != "media.bin" else "wechat_file.bin")
        await asyncio.to_thread(file_parser.save_latest_inbox_file, user_id, filename, file_bytes, ctype)

        extracted, kind = await asyncio.to_thread(file_parser.extract_file_text, file_bytes, filename)
        size_kb = round(len(file_bytes) / 1024, 1)
        if not extracted or kind == "binary":
            await asyncio.to_thread(
                send_wechat_notification,
                "",
                f"已收到文件：{filename}（{size_kb} KB）。\n暂不支持直接解析该二进制格式正文；回复「存到电脑」可直接保存到电脑 D:\\Inbox\\{filename}（0 Token）。",
                user_id,
            )
            return

        prompt = (
            f"用户转发了一个微信文件：{filename}（类型：{kind}，{size_kb} KB），已暂存在网关 24h 收件箱。\n"
            f"以下是提取到的文件内容：\n{extracted[:6000]}\n\n"
            f"请用精简中文帮用户提炼核心重点或结论，并在末尾简短提示回复「存到电脑」可将该原文件存入电脑 D:\\Inbox。"
        )
        ai_reply = await _run_deepseek_agent(user_id, prompt)
        await asyncio.to_thread(send_wechat_notification, "", f"【已解析 {filename}】\n{ai_reply}", user_id)
    except Exception as exc:
        logger.exception("File processing failed")
        await asyncio.to_thread(send_wechat_notification, "文件解析异常", str(exc)[:300], user_id)


def handle_wecom_post(msg_signature: str, timestamp: str, nonce: str, raw_xml: str) -> str:
    """校验解密后立刻在后台异步处理，保证 20ms 内应答腾讯。"""
    fields = decrypt_wecom_xml(msg_signature, timestamp, nonce, raw_xml)
    msg_type = fields.get("MsgType", "").lower()
    from_user = fields.get("FromUserName", "")
    msg_id = fields.get("MsgId", "")

    if not _mark_msg_seen_if_new(msg_id):
        logger.info("Duplicate MsgId %s ignored", msg_id)
        return "success"

    text = ""
    if msg_type == "text":
        text = fields.get("Content", "").strip()
    elif msg_type == "voice":
        text = fields.get("Recognition", "").strip()
        if not text and from_user:
            asyncio.create_task(_process_voice_fallback(from_user, fields.get("MediaId", "").strip()))
            return "success"
    elif msg_type == "image":
        media_id = fields.get("MediaId", "").strip()
        if media_id and from_user:
            asyncio.create_task(_process_image_message(from_user, media_id))
        return "success"
    elif msg_type == "file":
        media_id = fields.get("MediaId", "").strip()
        hinted_name = (fields.get("Title") or fields.get("FileName") or "").strip()
        if media_id and from_user:
            asyncio.create_task(_process_file_message(from_user, media_id, hinted_name))
        return "success"
    elif msg_type == "event":
        return "success"
    else:
        return "success"

    if text and from_user:
        asyncio.create_task(_process_user_message(from_user, text))
    return "success"
