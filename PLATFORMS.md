# 平台适配器开发指南

项目使用 `scheduler_app/platforms/` 作为运行平台扩展点。网页、任务模型和调度器只依赖平台注册表，不直接依赖具体平台实现。

## 当前平台

| 平台 ID | 名称 | 状态 | 额度重置调度 |
| --- | --- | --- | --- |
| `codex` | Codex | 已实现 | 支持 |
| `workbuddy` | WorkBuddy | 待实现 | 待适配器声明 |
| `dsh` | DSH | 待实现 | 待适配器声明 |

页面最左上角侧边栏的「运行平台」是可选项，可筛选全部平台或具体平台；新建任务会自动沿用当前所选平台。未实现的平台可以保存任务，但任务会保持暂停，不能启用或立即执行。

## 目录结构

```text
scheduler_app/platforms/
├─ __init__.py       平台注册表、基类和异常
├─ codex.py          Codex 适配器（已实现）
├─ workbuddy.py      WorkBuddy 占位适配器
└─ dsh.py            DSH 占位适配器
```

## 适配器接口

每个平台继承 `PlatformAdapter`，至少实现以下属性：

```python
class ExampleAdapter(PlatformAdapter):
    id = 'example'                       # 保存到任务中的 platform 值
    name = 'Example'                     # 网页显示名称
    implemented = True                   # 改为 True 后才能启用任务
    supports_reset_schedule = False      # 是否支持按额度重置时间调度
    requires_session_binding = False     # 是否必须绑定已有 Codex 会话
    description = 'Example 平台适配器'
    menu = (                              # 该平台在左侧总菜单中显示的页面
        {'id': 'tasks', 'label': 'Example 任务', 'description': '任务说明'},
        {'id': 'logs', 'label': 'Example 记录', 'description': '记录说明'},
    )
```

`menu` 决定该平台在左侧总菜单中显示哪些页面。Codex 的菜单包含 `tasks`、`projects`、`logs`；WorkBuddy 和 DSH 当前只声明 `tasks`、`logs`，所以不会显示 Codex 的项目管理，也不会出现从 Codex 导入项目的入口。

执行入口：

```python
def execute(self, task, save_submission, save_turn, save_thread):
    ...
```

- `task` 包含平台无关字段：`platform`、`name`、`prompt`、`mode`、`when`、`window`、`enabled`。
- Codex 任务还会包含 `project`、`thread_id`、`create_new`、`session_name`、`model`。
- 如果平台能返回提交回执，调用 `save_submission(receipt_id)`。
- 如果平台能跟踪单次执行，调用 `save_turn(turn_id)`。
- 正常返回表示本轮完成；抛出 `RuntimeError` 会记录为执行失败。
- 仍处于占位状态时，基类会抛出 `PlatformNotImplemented`。

状态核对入口：

```python
def verify(self, task):
    ...
```

返回统一字典：

```python
{
    'status': 'completed',   # completed / interrupted / failed
    'completedAt': 123456,   # 结束时间；非 completed 时用于确认轮次已结束
    'error': {'message': '失败原因'},
}
```

如需平台专属字段，可以覆盖：

```python
def validate(self, fields, data):
    ...
    return fields
```

## 实现 WorkBuddy 的步骤

1. 编辑 `scheduler_app/platforms/workbuddy.py`，把 `implemented` 改为 `True`，实现 `execute` 和需要的 `verify`。
2. 如果需要平台专属配置，在 `validate` 中校验；在前端 `index.html` 和 `app.js` 中增加对应输入项，并在 `saveTask` 中随任务提交。
3. 保持 `platform='workbuddy'` 不变，不要修改或删除已有 Codex 任务字段。
4. 在 `tests/test_scheduler.py` 中补充成功执行、失败和状态核对测试。
5. 运行：

   ```powershell
   python -B -X utf8 -m unittest discover -s tests
   ```

6. 更新 `scheduler_app/__init__.py` 的版本号、`README.md` 和 `CHANGELOG.md`。
7. 在自己的 Fork 分支提交 PR，目标分支为 `Cuijun0806/codex-task-manager` 的 `main`。

## 增加新平台

1. 在 `scheduler_app/platforms/` 下新建例如 `newplatform.py`。
2. 定义继承 `PlatformAdapter` 的适配器并导出 `ADAPTER`。
3. 在 `scheduler_app/platforms/__init__.py` 的 `_build_registry()` 中导入并注册该适配器。
4. `/api/platforms` 和网页下拉框会自动读取新平台，无需修改调度器核心。
5. 补充测试和文档，提交 PR 到 `main`。

## 合并要求

- 保留 Codex 适配器和所有已有测试通过。
- 不修改现有任务的 `platform='codex'` 数据，不删除 SQLite 字段。
- 未实现或实验性平台默认 `implemented = False`，避免误启用。
- 一个 PR 尽量只完成一个平台，方便独立审查和回滚。
