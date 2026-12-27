from .. import codex
from . import PlatformAdapter


class CodexAdapter(PlatformAdapter):
    id = 'codex'
    name = 'Codex'
    implemented = True
    supports_reset_schedule = True
    requires_session_binding = True
    description = 'Codex 桌面端项目会话'

    def execute(self, task, save_submission, save_turn, save_thread):
        return codex.run_task(task, save_submission, save_turn, save_thread)

    def verify(self, task):
        return codex.verify_turn(task['thread_id'], task['turn_id'])


ADAPTER = CodexAdapter()
