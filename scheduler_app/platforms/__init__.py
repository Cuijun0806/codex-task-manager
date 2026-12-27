class PlatformNotImplemented(RuntimeError):
    pass


class PlatformAdapter:
    id = ''
    name = ''
    implemented = False
    supports_reset_schedule = False
    requires_session_binding = False
    description = ''
    menu = ()

    def execute(self, task, save_submission, save_turn, save_thread):
        raise PlatformNotImplemented(f'{self.name or self.id} 平台适配器尚未实现。')

    def verify(self, task):
        raise PlatformNotImplemented(f'{self.name or self.id} 平台暂不支持轮次核对。')

    def validate(self, fields, data):
        return fields

    def public_info(self):
        return {
            'id': self.id,
            'name': self.name,
            'implemented': bool(self.implemented),
            'supports_reset_schedule': bool(self.supports_reset_schedule),
            'description': self.description,
            'menu': [dict(item) for item in self.menu],
        }


def _build_registry():
    from .codex import ADAPTER as codex_adapter
    from .dsh import ADAPTER as dsh_adapter
    from .workbuddy import ADAPTER as workbuddy_adapter

    return {
        adapter.id: adapter
        for adapter in (codex_adapter, workbuddy_adapter, dsh_adapter)
    }


_ADAPTERS = _build_registry()


def get_platform(platform_id):
    return _ADAPTERS.get(platform_id)


def list_platforms():
    return [adapter.public_info() for adapter in _ADAPTERS.values()]


def register_platform(adapter):
    if not getattr(adapter, 'id', ''):
        raise ValueError('平台适配器缺少 id。')
    _ADAPTERS[adapter.id] = adapter
    return adapter
