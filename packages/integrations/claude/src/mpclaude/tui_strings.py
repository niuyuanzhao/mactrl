"""User-facing copy catalog for claude-select: Textual workbench, CLI menu, and backend.

Every visible label, hint, notification, prompt, and status-line text of the
workbench, the fzf menu rows, the confirm prompts, and the backend results is
looked up here by a stable message id, so presentation logic never embeds
localized strings. The catalog ships the zh-CN copy that claude-select
displays; placeholders use ``str.format`` field names, except the
``banner.tool_failed`` entry, which is a printf(1) format consumed by sh.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

UI_TEXT: Final[Mapping[str, str]] = MappingProxyType({
    # Footer binding descriptions.
    "binding.filter": "过滤",
    "binding.cycle_pane": "切栏",
    "binding.new_session": "新开",
    "binding.mkdir": "建目录",
    "binding.direct": "直连",
    "binding.open_shell": "独立 Shell",
    "binding.refresh": "刷新",
    # Header bar.
    "header.brand": "◆ claude-select",
    "header.running_pill": "● {count} 运行中",
    "header.bell_pill": "🔔 {count} 待处理",
    "header.shell_button": ">_ Shell",
    "header.filter_placeholder": "/ 搜索会话、项目、目录、工具…",
    # Narrow tab bar.
    "tab.running_initial": "1 运行中(0)",
    "tab.running": "1 运行({count}){bell}",
    "tab.running_bell": " 🔔{count}",
    "tab.recent": "2 最近",
    "tab.dirs": "3 文件夹",
    "tab.tools": "4 工具",
    # Pane headers.
    "pane.running_title": "运行中会话",
    "pane.running_title_count": "运行中会话 ({count})",
    "pane.running_hint": "Enter 切换 · x 关窗",
    "pane.tools_title": "工具",
    "pane.tools_hint": "Enter 打开/切换 · x 关窗",
    "pane.recent_title": "最近项目",
    "pane.recent_title_count": "最近项目 ({count})",
    "pane.recent_hint": "Enter 选会话 · n 新开 · d 直连",
    "pane.dirs_title": "文件夹",
    "pane.sessions_title": "选会话",
    "pane.sessions_title_dir": "{dirname} · 选会话",
    "pane.sessions_loading_dir": "{dirname} · 加载中…",
    # Inline buttons.
    "button.dir_mkdir": "+ 目录",
    "button.dir_new": "+ 新开",
    "button.dir_history": "↻ 历史",
    "button.dir_direct": "⚡ 直连",
    "button.dir_home": "~",
    "button.dir_root": "/",
    "button.back": "← 返回",
    "button.sessions_direct": "⚡ 直连",
    "button.sessions_new": "+ 在此新开",
    "button.cancel": "取消",
    "button.confirm": "确认",
    "button.create": "创建",
    # Direct-subscription launchers (bypass UCP gateway).
    "direct.title": "直连官方订阅（绕过 UCP 网关）",
    "direct.location": "目录：{path}",
    "direct.hint": "直接使用本机官方 OAuth / 订阅凭据启动，不经过 UCP / CPA 网关。",
    "direct.claude_resume": "⚡ Claude Code（直连恢复此会话）",
    "direct.claude_new": "⚡ Claude Code（直连新对话）",
    "direct.claude_tool": "Claude Code（直连订阅）",
    "direct.codex_tool": "Codex（直连新对话）",
    "direct.codex_resume_tool": "Codex（直连选历史 --all）",
    "direct.agy_tool": "AGY（直连新对话）",
    "direct.agy_continue_tool": "AGY（直连续上次 -c）",
    "direct.history_heading": "直连历史会话（AGY / Codex · Tab 切列表 · Enter 恢复）",
    "direct.cwd_badge": "当前目录",
    # Client and mode tags (shared across running windows, recent projects, and sessions).
    "client.claude_gw": "UCP",
    "client.claude_direct": "直连",
    "client.codex": "Codex",
    "client.agy": "AGY",
    "client.tool": "工具",
    "client.search_claude_gw": "cc claude ucp gateway 网关",
    "client.search_claude_direct": "cc claude dir direct 直连",
    "client.search_codex": "cdx codex",
    "client.search_agy": "agy antigravity",
    "client.search_tool": "app tool 工具",
    # Row decorations.
    "row.tool_window_aux": "工具",
    "row.direct_tool_aux": "直连",
    "row.bell_suffix": " · 待处理",
    "row.active_suffix": " · 当前",
    "row.parent_dir": ".. (上级)",
    "row.session_open": "已打开",
    "row.session_meta_suffix": " · {meta}",
    "row.session_history": "历史会话",
    # Empty and placeholder rows.
    "empty.running_filter": "没有匹配的运行中会话",
    "empty.running": "暂无运行中的会话",
    "empty.tools_filter": "没有匹配的工具",
    "empty.tools": "暂无可用工具",
    "empty.recent_filter": "没有匹配的最近项目",
    "empty.recent": "暂无历史项目",
    "empty.dirs_error": "无法读取目录：{error}",
    "empty.dirs_filter": "没有匹配的子目录",
    "empty.dirs": "当前目录下无子文件夹",
    "empty.sessions_filter": "没有匹配的会话",
    "empty.sessions": "这个目录还没有历史会话",
    "empty.sessions_loading": "正在读取会话列表…",
    # Notifications.
    "notify.dir_missing": "目录不存在：{path}",
    "notify.dir_unreachable": "目录不可访问：{path}",
    "notify.refresh_listener_failed": "刷新监听启动失败：{error}",
    "notify.refresh_publish_failed": "刷新监听未能发布到 tmux 会话选项 @claude-select-fzf",
    "notify.refresh_trigger_failed": "刷新触发失败：{error}",
    "notify.refresh_failed": "读取会话数据失败：{error}",
    "notify.task_failed": "后台任务失败：{error}",
    "notify.signal_setup_failed": "无法安装退出信号处理：{error}",
    "notify.action_failed": "{prefix}：{error}",
    "notify.mkdir_done": "已建目录：{name}",
    "notify.kill_done": "已关闭窗口 #{index}：{title}",
    "notify.kill_failed": "关闭窗口失败：{detail}",
    "notify.rmdir_done": "已删除空目录：{name}",
    "notify.rmdir_failed": "删除失败（{name}）：{detail}",
    # Action error prefixes.
    "error.generic": "操作失败",
    "error.new_session": "新开会话失败",
    "error.switch_window": "切换窗口失败",
    "error.open_tool": "打开工具失败",
    "error.open_direct": "直连启动失败",
    "error.resume_session": "恢复会话失败",
    "error.open_shell": "打开独立 Shell 失败",
    "error.detach": "挂起客户端失败",
    # Confirmation modal copy.
    "confirm.kill_tool_title": "关闭工具窗口？",
    "confirm.kill_session_title": "关闭会话窗口？",
    "confirm.kill_target": "#{index}  {title}",
    "confirm.kill_tool_detail": "将关闭该工具窗口，可随时从「工具」重新打开。",
    "confirm.kill_session_detail": "对话记录已落盘，仅结束当前前台窗口；可随时从「选会话」恢复。",
    "confirm.kill_label": "关闭窗口",
    "confirm.rmdir_title": "删除空文件夹？",
    "confirm.rmdir_detail": "仅执行 rmdir；若目录非空或无权限会自动拒绝，绝不递归删除。",
    "confirm.rmdir_label": "删除目录",
    # Directory creation modal copy.
    "mkdir.title": "新建文件夹",
    "mkdir.location": "位置：{path}",
    "mkdir.placeholder": "输入文件夹名称…",
    # Backend results (folder validation, mkdir/rmdir, actions).
    "backend.dirname_empty": "文件夹名不能为空",
    "backend.dirname_dots": "名称不能是 . 或 ..",
    "backend.dirname_separator": "名称不能包含 /、\\ 或空字符",
    "backend.dirname_control": "名称不能包含控制字符",
    "backend.dir_exists": "目录已存在：{name}",
    "backend.mkdir_denied": "无权限在当前位置建目录：{name}",
    "backend.mkdir_failed": "新建失败：{error}",
    "backend.rmdir_missing": "目录不存在",
    "backend.rmdir_denied": "无权限删除该目录",
    "backend.rmdir_not_empty": "目录非空，已拒绝删除",
    "backend.rmdir_failed": "无法删除：{error}",
    "backend.action_failed": "claude-select --action {verb} 失败（rc={rc}）",
    # fzf menu rows (ACTION<TAB>KEY<TAB>DISPLAY).
    "menu.running_head": "──────── 运行中 (双击切换 · Ctrl-X 关) ────────",
    "menu.running_empty": "  (暂无运行中的会话)",
    "menu.tools_head": "──────── 工具 ────────",
    "menu.shell_row": ">_ 独立 Shell",
    "menu.shell_hint": "(单实例 · Ctrl-B s 返回)",
    "menu.tools_warning": "  ⚠ 工具登记表 {reason}",
    "menu.tools_empty": "  (登记表里没有工具:{path})",
    "menu.recent_head": "──────── 最近项目 (双击恢复 · 选会话) ────────",
    "menu.recent_empty": "  (暂无历史项目)",
    "menu.dirs_head": "──────── 文件夹 · {dir} ────────",
    "menu.new_here": "＋ 在此新开会话(新对话)",
    "menu.resume_here": "↻ 在此恢复历史(选会话)",
    "menu.mkdir_row": "📂＋ 新建文件夹…",
    "menu.sessions_head": "──────── {name} · 选会话 (Esc 返回) ────────",
    "menu.sessions_back": ".. 返回",
    "menu.sessions_empty": "  (这个目录还没有会话)",
    "menu.untitled": "(无标题)",
    "menu.session_open_meta": "{age} ago · 已打开 #{index}",
    "menu.session_meta": "{age} ago · {kib}K",
    "menu.project_meta": "{age} ago · {count} sess",
    "menu.fzf_prompt": "claude ▸ ",
    "menu.fzf_header": "双击/Enter 选择 · 📁 进目录 · Ctrl-X 关会话/删空文件夹(均确认) · Ctrl-R 刷新 · Esc 挂起",
    # Tool registry diagnostics shown as warning rows.
    "registry.unreadable": "无法读取 {path}：{error}",
    "registry.bad_name": "第 {line} 行:名字「{name}」只许字母/数字/_.-,且不能叫 menu",
    "registry.no_command": "第 {line} 行:{name} 没有命令(格式:名字 | 菜单文字 | 工作目录 | 命令)",
    "registry.duplicate": "第 {line} 行:名字 {name} 和第 {first} 行重复",
    # Interactive prompts run on the menu terminal (--mkdir, --xrm).
    "prompt.dir_missing": "目录不存在:{path}",
    "prompt.mkdir": "在 {path} 下新建文件夹\n名字(留空取消): ",
    "prompt.cancelled": "已取消。",
    "prompt.created": "✓ 已建:{path}",
    "prompt.create_failed": "✗ 建失败(已存在?无权限?)",
    "prompt.window_gone": "窗口已不在。",
    "prompt.close": "关闭会话窗口?\n  {index}: {name}\n(Claude 对话已落盘,只丢正在跑的这一轮;重开 ↻ 恢复即回) [y/N]: ",
    "prompt.closed": "✓ 已关:{name}",
    "prompt.close_failed": "✗ 关失败",
    "prompt.rmdir": "删除空文件夹?\n  {path}\n(仅当为空才删;非空 / 无权限会自动失败) [y/N]: ",
    "prompt.removed": "✓ 已删:{path}",
    "prompt.remove_failed": "✗ 删不了:非空 / 无权限",
    # Window banners after a failed command (the window stays until Enter).
    "banner.tool_failed": "\\n\\033[1;91m[%s 异常退出 rc=%s]\\033[0m 上面就是原因,按回车关闭…\\n",
    "banner.enter_failed": "\n\x1b[1;91m[进入会话失败 rc={rc}]\x1b[0m 上面就是原因,按回车关闭…",
    # Standalone shell status rows (fallback until tmux.conf defines them) and status-line messages.
    "shell.row0_fallback": "#[fill=colour235,bg=colour235,fg=colour231,bold] ▾ 收起 Shell #[fg=colour245,nobold]  独立 Shell "
                           "#[default]",
    "shell.row1_fallback": "#[fill=colour235,bg=colour235,fg=colour244]   Ctrl-B s 收起 Shell #[default]",
    "shell.entered": "独立 Shell（Ctrl-B s 收起 Shell）",
    "shell.split_close_hint": "收起 Shell：请点独立 Shell 栏右侧的 ×",
    # Command-line diagnostics.
    "cli.no_tmux": "claude-select: tmux 未安装,请先安装 tmux(brew install tmux)。",
    "cli.no_claude": "claude-select: claude 未安装,请先安装 Claude Code。",
    "cli.no_fzf": "claude-select: fzf 未安装,备用菜单需要它(brew install fzf)。",
    "cli.default_hint": "claude-select: 用 'claude-select'(无参)从普通终端进入,或按 Ctrl-B p 打开菜单浮窗。",
    "cli.bad_context": "claude-select: {error}",
    "cli.anchor_not_started": "tmux 锚点任务 {label} 没起来,这次的服务器挂在当前登录名下:断开后里面的会话读不了受保护的目录。",
    "cli.anchor_unanchored": "tmux 树挂在 {name}(pid {pid})名下,不是锚点任务:它一退出,窗格和 Claude 会话就读不了受保护的目录。"
                             "修:在 {label} 下重启 tmux 服务器(会话不丢)",
    "cli.tui_unavailable": "claude-select: Textual 菜单不可用({error}),改用 fzf",
    "cli.tui_failed": "claude-select: Textual 菜单出错({error}),改用 fzf",
    "cli.bad_enter": "claude-select: --enter 参数无效:mode={mode}",
    "cli.sync_failed": "claude-select: 抄名失败:{error}",
    "cli.watch_reexec_failed": "claude-select: 标题监视进程换到解释器 {python} 失败:{error}",
    "cli.watch_reexec_missed": "claude-select: 标题监视进程重启后仍未运行在 {python} 上(MP_PYTHON 指向别处?),本进程不再切换",
})


def ui(key: str, **fields: object) -> str:
    """Return the catalog text for key, formatted with the given placeholder fields."""
    template = UI_TEXT[key]
    return template.format(**fields) if fields else template
