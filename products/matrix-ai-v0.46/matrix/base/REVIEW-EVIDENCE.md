# 审阅与采集证据格式

何时读：准备方向确认、截图/人工看稿、实现走查或实际操作记录。阶段操作见[阶段检查](STAGE-GATES.md)，字段定义以[共同工具](tools/practice_profiles.py)与[证据工具](tools/review_evidence.py)为准。

## 展示与完整答复

阶段提请可附 `display_ref`，只填四个字符串键值对：`host`（宿主）、`session`（会话号）、`path`（须逐字等于绑定的会话记录路径）、`message_id`（记录类型为 `assistant` 时取该行的 `uuid`，为 `response_item` 时取该行在 JSONL 中从 1 起算的行号的十进制字符串）。不附时记为未核对，不拦截。

确认绑定使用 `matrix-review-binding/1`：`request_id`、`scope`、`display:{path,sha256}`、`response:{path,sha256,response_id,message_sha256}`、`person`、`quote`、`outcome:"approved"`；方向另加 `direction_sha256`，scope为做法档实际活动ID数组；输入准入scope为该次展示描述。`quote` 必须是完整消息，不能从否定或有条件答复截出确认。`response_id` 可定位来源JSON的 `messages:[{id,text}]` 中一条完整消息；省略时取整个来源文件。`message_sha256` 用证据工具的 `digest` 计算。记录实答，不能补造人的决定。

PM的展示与答复使用同一scope；方向另冻结全部活动ID。`human_review`、`stage_confirmation`或`intake_admit`消费已答复的human_attention，见[阶段检查](STAGE-GATES.md)。单对话保存binding后运行 `python3 matrix/base/tools/review_evidence.py --project . --review-binding <项目相对JSON>`，返回 `review_receipt:{path,sha256}`。binding写`actor:"user"`；方向还须`direction_draft:{path,sha256}`，展示正文含本轮direction_sha256，工具核实际草稿并计算消息摘要；人工看稿附实际`artifacts` refs。回执的context保留绑定，files保留逐字节副本。全部校验成功才登记答复来源；失败可改正重试。同一来源文件（带response_id时为文件加ID）不能批准另一次展示；内容变更须展示新版并记录新答复。文件工具不认证人或替代宿主隔离。

direction_draft取--draft返回的draft（真实草稿path/sha256，也可取tool_receipt内的contract），不是贴合记录使用的direction_reference。方向scope恰好覆盖全部活动ID；工具统一顺序再登记。display是含方向摘要与稿件链接的实际展示正文，不是预览或工具JSON。展示遗漏摘要须补展示后取得真实答复，不能改写旧展示；仅字段填错可改正重试。

每次收到真实答复，另存为该次提请的来源文件，如按提请ID命名；同文答复可分别登记。messages JSON须用response_id选定完整答复，不能整份作为另一答复。工具分不出复制旧答复与新答复，复制旧答复批准另一展示等同伪造；不得自编宿主消息ID。代理自写展示或编造消息也可能被接受，须由宿主保障真实来源。

团队先用`human_attention`展示并登记实答，inputs为成果路径、scope与状态一致。`human_review`带同一attention_id、task_id、展示、来源、原话、范围，取返回的task.human_review.review_receipt。无任务的阶段用`stage_confirmation`，传state文件、attention_id、person，取review_receipt放入response。两者消费原请求，不新增人审；不能用内部函数或自制回执代替。

## 实际截图与人工回退

方向顶层写 `viewport`，如 `1280x800`。方向、外观试做、骨架和贴合记录的PNG须可解码，像素等于数值视口乘scale，scale不得小于1，不能用缩略图冒目标视口。截图用 `screenshot:{path,sha256}`；方向中放 `parts.screenshot`。各自的 `capture_binding` 格式相同：

```json
{"artifacts":[{"path":"实际预览或成果","sha256":"摘要"}],
 "pixel_size":[1280,800],"viewport":"1280x800","scale":1,
 "method":"实际采集方式","state":"所见代表状态","source":"采集来源",
 "receipt":{"path":"采集记录.json","sha256":"摘要"}}
```

`artifacts` 在方向中绑定当前 `parts.preview`，其他记录绑定其全部实际 `artifacts`。采集时保存receipt文件：内容为同一binding去掉 `receipt` 后加 `screenshot_sha256`。保留真实采集与资源版本；仅同来源且同状态的独立采集可同字节；若图SHA与方向/前段相同而绑定成果或状态不同，拒绝并需采本次实际成果。不能拿旧记录冒本次。程序核对尺寸、摘要和关联，不认证画质或实际操作者。

缺采图能力时保留实际预览、视口展示记录与失败/限制，写 `capture_unavailable`、`manual_review:{path,sha256}`（方向用 `parts.manual_review`）。PM可先登记待人看稿的展示；这不产生成功草稿回执，也不假定人已看过。同一次P-1实际答复后，`confirmation.review_receipt`可兼作方向及方向贴合的人工看稿回执，不另增人审；失败或有条件答复保留待决。其他人工看稿用 `human_review_receipt`，绑定实际展示、完整人的答复及本次成果 `artifacts`；团队核名单，单对话用真实用户答复。人工模式带截图仍须核真实答复与看稿人，不能由代理自写一句话冒人看过。

## 阶段实际记录与历史接力

操作/时序、试玩与D-6结构记录按[阶段证据格式](STAGE-EVIDENCE.md)。当前完成核验活成果；成功封存所有实际读取的材料，在快照中自检通过才登记stage-receipts并发回执。后段使用已登记的真实阶段证据，不接受仅自制bundle。实例退役不抹掉已验事实，新复核仍须在任。范围不变的契约接续条件同该页。

独立准入中两生产者证据的来源与控制派生按[组合证据](../orchestration/EXPERT-SCENARIO-VIEW.md)，不改写作者原件或独审结论。

## 项目身份与登记链

首次封存前懒生成 `management/project-identity.json`（`matrix-project-identity/1`）：`project_id`、UTC `created_at`、`created_by`、安装回执的 `package`（无则 null）；安装不预建。PM 初始化读取或创建同一身份。身份只写一次，修改内容的重写拒绝。

每次封存的 manifest context、新阶段回执带同一 `project_id`；`management/project-chain/<六位序号>.json` 登记 `project_id,seq,prev_sha256,kind,ref:{path,sha256},mode_at_seal,recorded_at`。首项前摘要为 null，后项绑定上一文件的字节；序号排他发布，链失败不发布成功回执。`mode_at_seal` 按当时任务库、实例配置、人员表是否存在记录。缺身份的旧回执仍可普通校验，不能因此接入团队。

`p1_connection`保存stage_receipt、confirmation_receipt、reviewed_direction、parts、checker_mode、原检验者及operator/at/event_id；项目身份绑定写在同一任务库事务。`resolve_p1_source(root,db,receipt)`重核后返回direction_sample或p1_connection；字段不替代封存证据。适用条件与身份操作见[接入规则](../orchestration/PRODUCTION-ADMISSION.md#单对话p-1接入)。
