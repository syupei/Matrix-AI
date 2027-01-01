# 平台协议 matrix-platform/1

入口：[platform_api.py](tools/platform_api.py)。字段表：[platform_contract.py](tools/platform_contract.py)；机器信封：[schema](schemas/platform-request.json)。见[guide](PLATFORM-GUIDE.md)。

## 信封与身份

所有请求含 protocol、request_id、project_id、op，params 为对象。写请求另含 event_id；修改任务或运行带当前 expected_revision，运行权带 expected_generation。未知字段拒绝。CLI 的 principal 不认证写入；可信控制器 Python `handle` 的 principal 由宿主认证后提供，映射active/actor/operations/task_ops。tasks.command 禁止正文传 actor/event_id；既有 PM 权限及人工批准检查照常执行。

同request_id同正文返回原结果。相同 event_id 的等价事件可换 request_id 重试；内容变化报 IDEMPOTENCY_CONFLICT。收到原领取结果须核对run_id，不能重启。宿主认证访问；隔离执行者不能任意调用。

`protocol` 只接受 `matrix-platform/1`，`handle` 对其他版本报 `UNSUPPORTED_PROTOCOL`，新增字段须有缺省值且不升主版本。

## 操作

| 操作 | params 与行为 |
| --- | --- |
| capabilities | 无；协议、操作、运行器版本、模型映射与能力状态/证据 |
| inspect / validate | 无；运行权、配置能力及事件修订，不认证专业质量 |
| tasks.query | op（默认 status），按查询可带 id/text/name/detail；status/task/team/find/continue/project/resolve_instance |
| tasks.command | PM命令体，省略 actor/event_id；业务修改仍须原命令要求的修订和授权 |
| expert.list | 无；只读包、版本、契约和实例绑定，仅供核对，是否重导由人决定，放行仍走现有关卡 |
| expert.prepare | id/version/profession/url/commit，可选 subdir；固定来源进入 awaiting_adaptation |
| expert.adapt | id/version/methods/review，可选 unresolved、stages；保存改写、审查及承接阶段，未声明阶段时按完整专业处理，未决冲突进入 blocked |
| expert.validate | id/version/evidence；核对真实作者与独审run、报告、动态专业契约和交回，封存验证闭包，记录操作者 |
| expert.enable | id/version/person/quote；记录授权与操作者，仅启用包 |
| expert.disable | id/version/reason；停用包，阻止关联实例新启动及在途成果自动交回；无关条目不受牵连，进程仍由平台停止 |
| actions.plan | 无；只读动作列表 action_id、revision、owner 及待 PM 判断事项 |
| actions.claim | action_id/expected_revision，可带已登记 parent_run；原子复核动作与运行权，登记 starting，返回运行与任务包 |
| runs.query | 可选 run_id；读取真实运行记录 |
| runs.event | run_id/expected_revision/kind；started 加 pid/model/receipt；model 加 reported_model/receipt（先于成果消费登记启动模型）；started/children 的宿主清单字段见 [RUNTIME](RUNTIME.md#4-启动检测与按需拉起)；accepted/heartbeat/unknown 加 receipt；接单用 task_received（见下）；执行 start 的 handover 加 summary/evidence、blocked 加 reason；commands（start仅report/production_feedback；check加review；attend限授权树协调；禁止actor/event_id）；failed 加 receipt；finished/stopped 加 receipt/exit_code，可选 usage |
| runs.cancel | run_id/expected_revision/reason；只记 cancel_requested，不宣称 stopped |
| runtime.configure | mode=local/external、expected_generation；无在途运行才切换；调用 principal 为唯一控制器 |
| scripts.inspect | 无；脚本精确 argv、权限及副作用配置 |
| scripts.request | id，可选空 args；只请求已登记脚本，拒绝增加任意实参 |

`task_received`：当前在途接收方在授写权前回执，附任务号、工作版本、已确认输入清单及摘要、实例、宿主运行号与回读结果；身份由通道绑定。`received` 绑定任务、版本与输入、实例和运行；`needs_input` 列缺件与补件人；单对话标 `same_instance`。控制器的 `accepted` 只记启动侧事实。

错实例、旧输入、未启用导入包或代签均拒，错误照下文；相同事件幂等返回原结果，内容变化报 `IDEMPOTENCY_CONFLICT`，重投不产生第二份接单记录。

独审/scenario_view见[专家接入](EXPERT-IMPORT.md)，passed不替代检验。

能力至少查询 launch、cancel、scripts、timers、write_isolation、session_resume、usage、model_selection。supported须实跑证据，未填unknown；自动领取要求launch/write_isolation/model_selection均supported。

## 状态、错误与恢复

运行沿用任务工具的 starting/running/not_started/exited/lost；signal 记录 accepted/heartbeat/unknown 等外层事实。unknown 不释放活动占用。cancel_requested 不等于退出。started.model 匹配领取标识；started/退出回执可另报 reported_model，见[适配](MODEL-FIT.md)；实例或配置变更使在途成果待核，仍可回报停止。结束事件不自动做专业检验或人的批准。

稳定错误码包括 INVALID_REQUEST、INVALID_JSON、UNSUPPORTED_PROTOCOL、PROJECT_MISMATCH、UNAUTHORIZED、INVALID_CONFIG、OWNER_MISMATCH、STALE_REVISION、NOT_READY、UNSUPPORTED、RUNS_ACTIVE、RUN_CLOSED、RUN_STOPPING、AUTHORIZATION_CHANGED、MODEL_MISMATCH、IDEMPOTENCY_CONFLICT、WORK_STOPPED、STORAGE_BUSY、STORAGE_ERROR、SOURCE_UNAVAILABLE；原业务规则拒绝统一为 REJECTED 并保留具体 message。WORK_STOPPED 表示受保护台账停工待核，保留 message 中的文件名，停止操作并交人核查，不可重试。STORAGE_BUSY、SOURCE_UNAVAILABLE 和可重查的 STALE_REVISION 标记 retryable=true。修订冲突须先重查最新版本。写入隔离探测超时或启动探测遇到 EBUSY、EAGAIN、EIO、EINTR 时，UNSUPPORTED 标记 retryable=true。探测返回非零退出码、启动探测遇到其他系统错误或其他 UNSUPPORTED 情形均不可重试。

领取成功、启动失败、失联和确实结束分别回报；事件事务与模型进程不属同一事务，启动不确定时保留 unknown 并核实，不靠租约到期重复启动。单机SQLite控制面跨机器须经一个可信服务串行访问，不把数据库放共享对象存储并发写。
