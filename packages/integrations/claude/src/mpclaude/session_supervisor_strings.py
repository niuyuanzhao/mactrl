"""User-facing copy catalog for the Claude session supervisor.

Status report lines, the message shown when a person closes a session, the reasons a
session is still waiting to move, and the one-shot inbox notices sent to a session
after an official respawn are looked up here by stable keys, so the supervisor logic
never embeds localized text. Placeholders use ``str.format`` field names. The catalog
ships the zh-CN copy the session menu displays.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

# The one command that starts the detached drainer; a full respawn does not start it.
DRAIN_START: Final[str] = "claude-session-supervisor drain --start"
RESPAWN_COMMAND: Final[str] = "claude-session-supervisor respawn"
STATUS_COMMAND: Final[str] = "claude-status"

SUPERVISOR_TEXT: Final[Mapping[str, str]] = MappingProxyType({
    # Status report.
    "status.sessions": "Claude 会话:{count} 个在跑",
    "status.sessions_empty": "(另有 {count} 个空会话,没开始,不占进程)",
    "status.where_windows": "窗口 {windows}",
    "status.where_interactive": "交互式,不在菜单里",
    "status.where_none": "没有窗口",
    "status.old_anchor": "  ← 还在旧锚点 {anchor} 下",
    "status.behind": "(旧版本)",
    "status.processes": "进程:{parts}(共 {total} 个 claude 进程)",
    "status.pending_header": "待搬({state}):",
    "status.drain_running": "自动搬运在运行",
    "status.drain_stopped": "自动搬运没在跑({command} 会重新启动它)",
    "status.pending_row": "  {project} {job}:{reason}",
    "status.no_pending": "待搬:没有",
    "status.failed_header": "交接未完成（不会自动重跑任务）:",
    "status.failed_row": "  {job}:{reason}",
    "status.recovery_header": "Monitor 恢复:",
    "status.recovery_rebuilt": "已重建",
    "status.recovery_waiting": "新版进程已到位,尚未确认重建",
    "status.recovery_events": "，新事件已送达",
    "status.recovery_row": "  {job}:{label}{event}",
    "status.retired": "旧锚点 {name}(pid {pid}):还为 {count} 个进程撑着权限({who});都结束后自动删掉旧 app、"
                      "撤掉它的完全磁盘访问,并弹通知告诉你",
    "status.retired_background": "后台命令",
    "list.separator": "、",
    # Closing a session from its window.
    "close.stopped": "已停止这个会话(对话保留,菜单里选它就能接着聊)。",
    "close.gone": "这个会话已经结束了。",
    "close.kept": "这个会话还在干活({work}),留在后台继续跑,完成后结果都在会话里。\r\n"
                  "要停:等它空了再从菜单打开它 /exit,或者 claude stop {job};看所有会话:" + STATUS_COMMAND,
    "close.turn": "正在回复",
    "close.tasks": "{count} 个后台任务{kinds}",
    "close.task_kinds": "({kinds})",
    "close.wake": "约好了时间再跑一轮",
    "close.busy": "忙",
    # Inbox notices sent once to a session after an official respawn (never a user prompt).
    "notice.label": "[本机更新器自动迁移通知；不是用户的新任务]",
    "notice.monitor": "事务 {transaction}：本会话已由官方 respawn 迁至新版客户端。下列 Monitor 的旧进程不能跨版本保留，"
                      "观察可能已经中断：{tasks}。",
    "notice.monitor_rules": "请依据本会话原有上下文检查被观察对象：仍有必要且尚未重建的观察，重新调用 Monitor；"
                            "已结束、已取消或不再需要的观察不要重建。只恢复观察，不得重跑训练、评测、构建或其他计算任务，"
                            "不得重启被观察的进程。若旧 Monitor 命令本身会启动计算或有其他副作用，不要自动重放。"
                            "保留原权限；权限拒绝、信息不足或恢复失败应明确报告，不要绕过。"
                            "这是一次性通知，重建前避免重复；请简短说明恢复结果。",
    "notice.forced": "事务 {transaction}：本会话在更新等待窗口结束时仍有未完成项，"
                     "已由官方 respawn 强制迁至新版客户端（避免留在旧版本被网关拦截）。",
    "notice.forced_rules": "请先检查现场与进度，向用户简短说明哪些后台任务或步骤被中断、如何恢复，"
                           "需要继续的观察或提问请重新发起，不得盲目重跑有副作用的计算或命令。",
    "notice.turn": "迁移时正在执行的这一轮回复已被中断。",
    "notice.queued": "迁移时有排队中的输入。",
    "notice.question": "迁移时有一项尚未回答的提问或权限确认{tool}，如仍需要请向用户重新发起。",
    "notice.question_tool": "（工具 {name}）",
    "notice.wake": "迁移前的定时唤醒不会跨版本保留，如仍需要请重新安排。",
    "notice.children": "迁移前运行中的嵌套子任务已随旧进程结束，请先检查其产出再决定是否补做。",
    "notice.tasks": "迁移前有未结束的{label}{ids}；后台 shell 可能仍在运行或其输出已在任务输出文件中，"
                    "请先检查现场和已有输出，不要直接盲目重跑有副作用的命令。",
    "notice.tasks_default": "后台任务",
    "notice.task_ids": "（ID: {ids}）",
})

# Public session status words of the official roster.
STATUS_WORDS: Final[Mapping[str, str]] = MappingProxyType({
    "busy": "忙", "idle": "空闲", "waiting": "等你", "blocked": "等你",
})

# Process roles of the claude processes behind the sessions, in report order.
ROLE_WORDS: Final[tuple[tuple[str, str], ...]] = (
    ("supervisor", "后台总管"), ("worker", "会话进程"), ("spare", "预备进程"), ("pty", "终端宿主"),
    ("attach", "窗口连接"), ("other", "其他 claude 进程"),
)

# Background task kinds as the job inventory names them.
TASK_WORDS: Final[Mapping[str, str]] = MappingProxyType({
    "local_bash": "后台命令", "monitor": "监控", "monitor_ws": "监控", "local_agent": "子 agent",
    "dynamic_workflow": "workflow", "session_cron": "定时任务", "mcp_task": "MCP 任务",
})

# Why a session is still left behind; the drainer never forces, a full respawn does at its deadline.
WAIT_WORDS: Final[Mapping[str, str]] = MappingProxyType({
    "foreground_turn_or_prompt_active": "正在干活,这一轮结束就搬",
    "queued_input_pending": "有排队的输入,处理完就搬",
    "awaiting_user_answer": "在等你回答,答完就搬",
    "foreground_activity_not_explained_by_inventory": "正在干活,这一轮结束就搬",
    "nontransferable_or_unverified_tasks": "有不能安全交接的后台任务(监控/子 agent):自动搬运等它结束才搬;"
                                           "下次 " + RESPAWN_COMMAND + " 等待期满会强制交接",
    "scheduled_wakeup_not_verified": "有定时唤醒:自动搬运等它结束才搬;下次 " + RESPAWN_COMMAND + " 等待期满会强制交接",
    "monitor_recovery_unconfirmed": "新版进程已到位,但 Monitor 尚未确认重建(不会重复发送)",
})
