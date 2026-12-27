from . import PlatformAdapter


class DSHAdapter(PlatformAdapter):
    id = 'dsh'
    name = 'DSH'
    implemented = False
    supports_reset_schedule = False
    requires_session_binding = False
    description = 'DSH 平台适配器（待实现）'
    menu = (
        {'id': 'tasks', 'label': 'DSH 任务',
         'description': 'DSH 平台适配器尚未实现，可先保存占位任务。'},
        {'id': 'logs', 'label': 'DSH 记录',
         'description': '查看 DSH 执行记录。'},
    )


ADAPTER = DSHAdapter()
