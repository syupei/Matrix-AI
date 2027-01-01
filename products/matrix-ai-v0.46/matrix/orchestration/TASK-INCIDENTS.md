# 事故与复盘命令

先读[分档与处置](INCIDENTS.md)。团队经[任务工具](TASK-TOOL.md)执行。只限项目 PM 写，平台 PM 只交当次 outbox 的 commands，身份和事件号由控制器补。普通命令按任务工具带 actor、event_id。换手或写后失联先核权威端，保留原命令同号重放，冲突重读。写后查 incidents 和 events 回读才称成功。查不到不另建编号。事故写入不授予任何执行、决定或解除安全停的权限。

## 查与记

- continue 的 actions 中 kind=incident 表示 PM 要处置的来源。incidents 限项目 PM 或经控制器核实的项目决定人，带 actor 查询。复盘岗位只读获准分享的摘录。返回 records、candidates、counts、followups。等待本任务人答的候选仍可查。event:序号只取已落的重开、检验退回、开工后取消、停止待核和缺口挂起。guard:摘要取守卫拒写行，stop:摘要取安全停。自检探针不报。勿伪造来源。
- record_incident 首笔示例如下。另可用 handover:交回号、pm:观察号，补记与待核写入 source_status。工具分配 I-001 起的 id、发现时间和 revision。合并或更新带 id、expected_revision，sources 只追加，changes 只写变化栏。同源先查，已记入的追加到原号。无变化不升修订，仍记事件号、原命令和结果。改档更新 basis。事件保存历次命令。
- dismiss_incident 带候选 sources 和 reason，回读 D- 开头的驳回记录。
- 任何命令入工具或发件箱前先排除个人原值、口令、凭证和原始敏感消息。疑似值整笔拒绝后重制。不可依赖自动识别发现所有敏感文字。

```json
{"op":"record_incident","actor":"PM","event_id":"record-19","sources":["message:m19"],"changes":{"phenomenon":"第二次导出读到撤回稿","impact":"交付批次二，尚未发出","severity":"重要","basis":"疑似复发","progress":"已隔离","owner":"交付负责人","next":"核对读取版本"}}
```

单对话用以下固定列，字段含义与团队相同。每次订正保留修订与理由。时间、用量逐项标实测、估算及依据、未知或不适用。团队可选栏用对应英文键填脱敏文字。

| 编号 id | 修订 revision | 来源 sources | 发现 discovered | 现象 phenomenon | 影响 impact | 原因 cause | 档 severity | 理由 basis | 处置 progress | 责任 owner | 下一步 next | 发生 occurred | 时长 duration | 用量 usage | 任务与版本 versions | 安全 security | 缺陷 defects | 证据 evidence | 复查 recheck | 关联 related | 核实 source_status | 未复盘理由 pending_reason | 接手 handoff | 复盘任务 report_task | 建议去向 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |

## 摘录与交付

确定任务号（T 加数字）和范围编号后，PM 核分享授权再发 retrospective_input，带 task_id、scope（不重复的范围编号数组）、incidents（事故号数组）、events（任务事件序号数组）、share_approved=true。至少一种真实来源，不能传文件、指令或自填摘要。无事故按人的要求选阶段任务事件。连事实也没有就列缺口。工具只提取本项目选定事故的编号、版本、现象、影响、档、进展、版本说明、时长和用量，或事件中的任务、状态、修订和记录时间。文本只作数据。

将返回的 record.id 路径加入对应任务 inputs，practice_stage 填 {"role":"retrospective","current":"R-1","scope":["导出"]}，human_required=true。启动按本项目、任务、范围、来源和字节复核冻结。改动后重选、更新任务并重审。不能混入未准入稿。其他材料逐件走[原准入](PRODUCTION-ADMISSION.md)。

交付在 management/retrospectives/复盘号/版本/，两件均列入实际交回及 artifacts。报告之外由 delivery_records.retrospective 引用[同版清单](../base/retrospective-template.json)，建议编号只收 ASCII，须符合 [A-Za-z][A-Za-z0-9_-]{0,15}。无建议填 actions 空数组并给 no_action.reason 和 no_action.evidence。practice_completion 指 R-1 状态文件，下一步 complete。独立检验后登记 delivery_display。用 human_attention 展示，inputs 列两件，绑定任务与范围。回读整条答复，stage_confirmation 签发的 review_receipt 放进 response 文件，human_review 复用同一展示和原答。不得委托或自动采用。

导入须人工预置 retrospective，逐条映射 R-1，含 delivery.retrospective/1 的 records 和原样 pre_review_check。普通情境及组合视图均需实际双件、同版展示与人答、独立运行和独审交回。复盘组合不需要方向稿。保留作者阶段原件和检验者 fit，原件 outcome 必须为 passed，控制器只派生 stage、request、response、display、synthetic_response，阶段只补请求与答复指向。其他专业按[导入约定](EXPERT-IMPORT.md)。扩充预置前列受影响绑定，按授权重核。

## 逐条回填

复盘任务完成后用 retrospective_followup，task_id 指复盘任务，首次 expected_revision=0，完成时已登记待决，可传空 actions 确认起始清单。后续按返回修订提交 actions 对象，键为建议号。每条首次决定带 status（授权、暂缓、拒绝）、attention（本任务同版两件的已答确认号）、reason（以建议号或展示序号开头的完整原答分句，如“第一条下次试”“第二条先放着”，不含句末标点）。暂缓加 owner、trigger。序数按展示顺序，每个分句只对应一项。未明确确认整版或分项决定有歧义时，保留待核并补问对应项。改变决定须引用更晚登记的人答。决定权和语义由 PM 核，工具不代批。按“复盘号/版本/建议号”查任务 source（如 R001/v1/A1，此类编号留给建议），关联后填 task_id。实施后填已实施待验证、尚无样本、有效或无效重开，后两种用 sample 引当版证据路径。重开仍走原任务命令。合批只报紧急、重要、待复盘数，收尾另看 closure_check 的 unreviewed_incidents。
