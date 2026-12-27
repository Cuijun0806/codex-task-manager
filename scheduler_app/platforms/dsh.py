from . import PlatformAdapter


class DSHAdapter(PlatformAdapter):
    id = 'dsh'
    name = 'DSH'
    implemented = False
    supports_reset_schedule = False
    requires_session_binding = False
    description = 'DSH 平台适配器（待实现）'


ADAPTER = DSHAdapter()
