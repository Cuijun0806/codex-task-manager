from .. import codex
from . import PlatformAdapter


class CodexAdapter(PlatformAdapter):
    id = 'codex'
    name = 'Codex'
    implemented = True
    supports_reset_schedule = True
    requires_session_binding = True
    description = 'Codex 桌面端项目会话'
    menu = (
        {'id': 'tasks', 'label': '任务调度',
         'description': '把定时提示词交给 Codex 桌面会话，或在额度恢复后自动新建项目会话。'},
        {'id': 'projects', 'label': '项目管理',
         'description': '从 Codex 导入项目目录，创建任务时可直接选择。'},
        {'id': 'logs', 'label': '执行记录',
         'description': '查看调度状态与 Codex 执行结果。'},
    )

    def execute(self, task, save_submission, save_turn, save_thread):
        return codex.run_task(task, save_submission, save_turn, save_thread)

    def verify(self, task):
        return codex.verify_turn(task['thread_id'], task['turn_id'])


ADAPTER = CodexAdapter()
