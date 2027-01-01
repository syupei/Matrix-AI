# 平台接入 guide

Matrix 管专业、任务、批准、就绪与成果采用；平台管模型进程、定时触发、凭证和实际权限。平台按本页接入。详细字段见 [协议](PLATFORM-CONTRACT.md)，专家转换见 [自带专家接入](EXPERT-IMPORT.md)。首批宿主附件与实测边界见[平台文档](https://github.com/syupei/Matrix-AI/tree/main/docs/platforms)。

平台附件同时声明已验证的负责人／执行者与模型组合；接入时按该范围配置，未验证组合另行验证。进程能够启动及交接成功，只证明相应链路，不等于具备复杂负责人的拆分、定级与检验安排能力，也不授予模型固定职级。

## 六步接入

1. **安装并准备项目。** 按发行包的 START.md 安装到新项目，按[前台接入](PLATFORM-SETUP.md#平台运行)先绑定前台窗口和已认证身份，再初始化任务库、确认人员与专业实例配置，随后配置后台 PM 与运行器。不要让运行器自动填入人的批准。平台身份映射来自已认证会话，而非请求正文的 actor。
2. **配置可信控制器。** 由平台维护 `management/runtime/platform-access.json`，格式为 `matrix-platform/1`；包含 project_id、principals、runners，可选 scripts。每个 principal 有 active、actor、operations 白名单及 task_ops 白名单；前台主体另用 sessions 列出它所在的宿主会话（host、session），只有列出的会话能登记人的决定；没有外层平台时，由本人在宿主会话之外的终端里用安装包的 `install.py --frontdesk-session 宿主:会话号 --apply` 换绑。配置不存凭证，执行实例不可修改它。
3. **验证能力。** 查询 capabilities；每个运行器逐项记录 supported/unsupported/unknown 与证据。启动、模型映射、实际写入隔离缺一项就不能自动执行。运行器配置中 models 把实例模型名映射到真实模型，argv 为可信参数模板（支持 `{workspace}`、`{model}`、`{effort}`；effort 来自已确认实例）。可配 cwd、unset_env 与 prepend_paths；任务不能覆盖模板。kernel 使用内核写边界，command-template 依赖已验证的宿主原生边界。先用无模型工作器验证协议与隔离，再验证实际模型。
4. **指定唯一执行方。** 在无在途运行时调用 runtime.configure，mode 为 local 或 external，expected_generation 来自 inspect。当前控制器 principal 取得运行权；原 scheduler 不再启动工作。local 使用本机参考控制器，external 由外层平台消费同一协议。没有配置运行权的原有本地流程保持原入口。
5. **计划、领取、执行、回报。** actions.plan 只读，选择 action_id，携带返回的 revision 调用 actions.claim。领取原子复核就绪并创建独立 run_id；平台随后启动。只重复相同请求不能再起进程。真实进程启动后回报 started，按[协议](PLATFORM-CONTRACT.md)登记本次结果，实际退出后回报 finished 或 stopped。成功退出不自动验收任务。
6. **核验后启用。** 验证重复领取、取消、失联、迟到、撤权、越界、同专业双实例和下游输入版本。保存宿主版本、系统、模型、权限配置及原始证据；只登记已验证范围。其它平台通过同一契约后再登记，不因能启动命令而自动认证。

导入专家准入时，作者领取动作带 `admission_expert`（id、version）。作者、独审及启用后的新启动都按实例登记复核写隔离证据。登记 host、host_sha256、version 和 template_sha256（去掉 capabilities 的登记按键排序、紧凑 JSON，非 ASCII 字符用 JSON 转义，再以 UTF-8 取 SHA-256）；宿主原生边界另附 probe_sha256。发现程序或模板改变即待接入，历史回执继续有效。参考控制器在启动前、启动后和退出后核对已登记的程序文件身份。同一用户在两次核对之间替换程序又换回原文件，可能无法识别。使用内核适配器时，启动后的核对可能早于宿主程序实际执行。用 set_env 将宿主状态指到 `{state}`，凭证留在宿主钥匙串。不得用 set_env 设置加载器或解释器的注入变量。每次启动前按 forbidden_state_files 扫描整个实例工作区的禁存名，再按 quarantine_paths 将旧配置目录移入本次隔离区。宿主原生边界下，下次运行可改工作区内的隔离区，留证请提前取走。登记 fresh_state 为真时，最后清空并重建 `{state}`，宿主上次留下的符号链接随之清除。未登记重建时，`{state}` 内有符号链接即拒启。即使登记重建，启动目录或程序须经 `{state}` 内链接解析时也拒启。

## 一次往返

CLI 只读请求可从 stdin 或 `--request request.json` 输入；`--principal` 不认证写入。写请求由宿主认证后的控制器调用 Python `handle(project, request, principal)`。运行凭据通道与受管交回见 [运行身份](TEAM-PLATFORM.md#运行身份)。

```sh
python3 matrix/orchestration/tools/platform_api.py --project . --principal controller --request request.json
```

只读请求示例：

```json
{"protocol":"matrix-platform/1","request_id":"plan-1","project_id":"example","op":"actions.plan","params":{}}
```

控制器的领取请求将 action_id 和 revision 换成计划中的当前值：

```json
{"protocol":"matrix-platform/1","request_id":"claim-1","event_id":"claim-1","project_id":"example","op":"actions.claim","params":{"action_id":"从计划返回","expected_revision":12}}
```

响应为 `{protocol,request_id,ok,result,revision}`；失败为 `{protocol,request_id,ok:false,error:{code,message,retryable}}`。stdout 只放 JSON，日志不混入响应。领取结果包含任务包、实例身份、实际配置模型、专家绑定与运行记录。

本机参考工作器完成领取与回报，并以进程组处理取消与超时：

```sh
python3 matrix/orchestration/tools/reference_worker.py --project . --principal controller --timeout 180
```

每次调用最多领取一个动作；平台可按授权并发调用，数据库原子决定可领数量。不在这里启动第二个业务调度器。实例按本次任务包“回报”一节给出的格式和路径写交接文件。控制器验证路径后以真实实例身份登记，执行者不能直接写任务库。

参考控制器须在宿主沙箱外运行（终端或系统服务）。每个控制器一个进程，同一进程里用线程并跑多个控制器会被拒。

macOS 上，带 argv 的 kernel 运行器在领取时探测写入隔离。通过后本进程不再探测。退出码 71 或失败时标准错误含 `sandbox_apply`，提示“待接入”并要求在宿主沙箱外运行。其他非零退出报“写入隔离探测失败（退出码 N）”，附标准错误前 200 字。超时报“写入隔离探测超时，请稍后重试”。缺少 `/usr/bin/sandbox-exec` 时跳过探测，启动时隔离器报 `reference write isolation unsupported on this system`，运行记为未启动。

## 平台必须保护的边界

- 管理工具只在可信控制器内调用。JSON 参数和 actor 字符串不承担身份认证；不能向隔离实例开放控制器的任意执行权限。
- 参考内核隔离器对带运行号的运行只放行本次接单回执、交回和临时缓存，start 运行另加写请求，check 运行另加审查通道；业务成果由控制器核过当前写权后代写；所有子进程受同一策略约束。它不提供读保密或网络隔离。原生宿主隔离适配须另有该版本实测证据；未知系统返回 unsupported。
- 专家包与任务源只读，正式源采用交给负责人或可信管理流程。额外写入权限需实际授权与独立验证，参考工作器不自动放宽。
- 凭证由平台保管；包、任务、候选和公开日志不携带密钥。传输层还应限制请求大小与访问范围。
- scripts.request 只登记配置中精确 argv 的执行请求，外层平台负责权限和生命周期；不把任意 shell 文本当开放接口。

## 常见情况

处理平台返回错误或运行状态不明时，读取[具体说明](PLATFORM-TROUBLESHOOTING.md)。

维护者可用 `expert.list` 核对包与现装版本，清单只供查询，是否重导由人定，放行依现有关卡。
