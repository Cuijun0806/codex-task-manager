from . import PlatformAdapter


class WorkBuddyAdapter(PlatformAdapter):
    id = 'workbuddy'
    name = 'WorkBuddy'
    implemented = False
    supports_reset_schedule = False
    requires_session_binding = False
    description = 'WorkBuddy 平台适配器（待实现）'
    menu = (
        {'id': 'tasks', 'label': 'WorkBuddy 任务',
         'description': 'WorkBuddy 平台适配器尚未实现，可先保存占位任务。'},
        {'id': 'logs', 'label': 'WorkBuddy 记录',
         'description': '查看 WorkBuddy 执行记录。'},
    )


ADAPTER = WorkBuddyAdapter()
