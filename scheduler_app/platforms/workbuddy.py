from . import PlatformAdapter


class WorkBuddyAdapter(PlatformAdapter):
    id = 'workbuddy'
    name = 'WorkBuddy'
    implemented = False
    supports_reset_schedule = False
    requires_session_binding = False
    description = 'WorkBuddy 平台适配器（待实现）'


ADAPTER = WorkBuddyAdapter()
