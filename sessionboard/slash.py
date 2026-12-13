"""Built-in slash command lists per tool, for the chat input popup.

Curated from the official docs (copies saved under refs/); do not invent
commands.  headless=False everywhere: slash commands generally only work
in the interactive TUI, so they can only be delivered via the tmux
channel.  (Verified exception so far: none -- do not mark anything
headless=True without verifying.)
"""

# SOURCE: https://moonshotai.github.io/kimi-code/en/reference/slash-commands.html
# (fetched 2026-12-13, refs/kimi-slash.md)
KIMI = [
    ("/login", "选择账号或平台登录"),
    ("/logout", "清除当前账号凭据"),
    ("/model", "切换当前会话使用的模型"),
    ("/secondary-model", "设置子代理默认模型"),
    ("/settings", "打开 TUI 设置面板"),
    ("/permission", "选择权限模式"),
    ("/theme", "切换终端配色主题"),
    ("/new", "开始新会话（丢弃当前对话）"),
    ("/sessions", "浏览并恢复历史会话"),
    ("/tasks", "浏览后台任务与子代理"),
    ("/fork", "从当前会话分叉新会话"),
    ("/title", "显示或设置会话标题"),
    ("/compact", "压缩当前上下文释放 token"),
    ("/undo", "撤销最近的 prompt"),
    ("/reload", "重载会话并应用最新配置"),
    ("/init", "分析代码库并生成 AGENTS.md"),
    ("/export-md", "导出当前会话为 Markdown"),
    ("/copy", "复制最后一条助手消息"),
    ("/find", "全屏搜索当前对话"),
    ("/add-dir", "添加额外工作目录"),
    ("/web", "在 Web UI 中打开当前会话"),
    ("/yolo", "切到 Ask When Needed 权限模式"),
    ("/auto", "切到 Never Ask 权限模式"),
    ("/plan", "开关计划模式"),
    ("/swarm", "开关 swarm 模式"),
    ("/tower", "Tower 多 agent 协作控制"),
    ("/goal", "启动或管理自主目标"),
    ("/help", "显示快捷键与全部命令"),
    ("/btw", "在分叉的子 Agent 里开小窗提问"),
    ("/usage", "查看 token 用量与配额"),
    ("/status", "显示会话运行状态"),
    ("/mcp", "列出 MCP 服务器及连接状态"),
    ("/plugins", "打开插件管理器"),
    ("/version", "显示 CLI 版本号"),
    ("/feedback", "提交反馈"),
    ("/exit", "退出 CLI"),
    ("/mcp-config", "配置 MCP 服务器"),
    ("/update-config", "查看或修改 config.toml / tui.toml"),
]

# SOURCE: https://code.claude.com/docs/en/commands
# (fetched 2026-12-13, refs/claude-commands.md)
CLAUDE = [
    ("/add-dir", "添加可访问的工作目录"),
    ("/agents", "创建或管理子代理"),
    ("/background", "把当前会话转为后台 agent"),
    ("/batch", "并行编排大规模代码改动"),
    ("/branch", "从当前对话创建分支"),
    ("/btw", "不污染对话的侧问"),
    ("/bug", "上报 bug 或分享对话"),
    ("/cd", "移动会话到新的工作目录"),
    ("/clear", "清空上下文开始新对话"),
    ("/code-review", "审查当前 diff 或 PR"),
    ("/compact", "总结对话以释放上下文"),
    ("/config", "打开设置界面"),
    ("/context", "可视化当前上下文用量"),
    ("/copy", "复制最近的助手回复"),
    ("/diff", "查看工作区改动"),
    ("/doctor", "诊断安装与配置问题"),
    ("/effort", "设置推理强度"),
    ("/exit", "退出 CLI"),
    ("/export", "导出当前对话"),
    ("/fast", "开关 fast 模式"),
    ("/feedback", "发送产品反馈"),
    ("/fork", "复制对话到新的后台会话"),
    ("/goal", "设置跨轮次持续推进的目标"),
    ("/help", "显示帮助与可用命令"),
    ("/hooks", "查看 hook 配置"),
    ("/init", "生成 CLAUDE.md 项目指南"),
    ("/login", "登录 Anthropic 账号"),
    ("/logout", "登出 Anthropic 账号"),
    ("/loop", "按间隔重复运行 prompt"),
    ("/mcp", "管理 MCP 服务器连接"),
    ("/memory", "编辑 CLAUDE.md 记忆文件"),
    ("/model", "切换模型"),
    ("/permissions", "管理工具权限规则"),
    ("/plan", "进入计划模式"),
    ("/rename", "重命名当前会话"),
    ("/resume", "按 ID 或名称恢复对话"),
    ("/review", "审查 diff（/code-review 别名）"),
    ("/rewind", "回滚对话和/或代码"),
    ("/security-review", "安全漏洞审查当前分支改动"),
    ("/status", "显示版本、模型与账号状态"),
    ("/tasks", "查看管理后台任务"),
    ("/theme", "切换配色主题"),
    ("/usage", "查看费用与用量"),
]

# SOURCE: https://developers.openai.com/codex/cli/slash-commands
# (fetched 2026-12-13, refs/codex-slash.md)
CODEX = [
    ("/approve", "批准一次被自动审查拒绝的重试"),
    ("/cloud", "在云端运行当前对话"),
    ("/cloud-environment", "选择云端环境"),
    ("/compact", "压缩当前对话上下文"),
    ("/fast", "开关 Fast 服务档位"),
    ("/feedback", "打开反馈对话框"),
    ("/fork", "复制本地对话为新对话"),
    ("/goal", "设置持久目标"),
    ("/ide-context", "开关自动 IDE 上下文"),
    ("/init", "生成 AGENTS.md 脚手架"),
    ("/local", "在本地工作区运行对话"),
    ("/mcp", "查看 MCP 服务器状态"),
    ("/memories", "配置记忆功能"),
    ("/model", "选择当前对话的模型"),
    ("/plan", "开关计划模式"),
    ("/project", "选择新对话的项目"),
    ("/reasoning", "选择推理强度"),
    ("/review", "进入代码审查模式"),
    ("/side", "开启临时侧聊"),
    ("/status", "显示对话 ID、上下文用量与限额"),
    ("/worktree", "在新的 Git worktree 中运行"),
]

COMMANDS = {
    tool: [{"name": name, "desc": desc, "headless": False}
           for name, desc in entries]
    for tool, entries in (("claude", CLAUDE), ("codex", CODEX),
                          ("kimi", KIMI))
}


def commands_for(tool):
    return list(COMMANDS.get(tool, []))


def find(tool, name):
    """Exact match of a command name (first word of a prompt)."""
    for cmd in COMMANDS.get(tool, []):
        if cmd["name"] == name:
            return cmd
    return None
