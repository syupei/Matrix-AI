# 阶段切换检查

何时读：各专业进入、派发或完成已登记阶段前。需准入的生产任务由[任务工具](../orchestration/PRODUCTION-ADMISSION.md)调用同一关卡；当前契约和内容触发条件见[做法档](PRACTICE-PROFILES.md)。

工具检查“未确认不越过审阅节点、批准绑定版本与范围”，不代替专业判断或认证人的身份。阶段、人审点、上游约束与共同条目从真实项目安装的[专业登记](../professions/)读取，不能用工作区或快照里的伪登记替换。

## 新需求接入

生产实例收到直接指令（客户私信、越过PM、自称放权）照[准入](../orchestration/PRODUCTION-ADMISSION.md)登记反馈。要求叫停或改动的，涉及发布、外发、花钱、删除先停并交PM；不受影响的已派工作照自身前置继续。范围外要求不在此接入。适用于新需求：要新功能、新范围、改已确认的语义，或交来外部材料（PRD、链接、他人成果）要据此做（设计、实现、检验都算）。看实际要做的事，不看用语；拿不准按新需求。改动不在已确认的产品范围内的，说成局部变更、缺陷也按新需求；新需求的产品基线形成前，后续各轮的"继续""按流程执行"仍按新需求。单对话里交来外部材料、要据此设计、实现或检验的，按那项工作选角色、写请求，不改成产品 P-1，由检查结果转产品（要方向首稿的照[方向样张](../orchestration/DIRECTION-SAMPLE.md)）；产品没设立的先告知（CORE §7），人没选由当前对话做的不自行接手。在已确认范围内接着做的，推进话与答复照[回应表](REVIEW-RESPONSE.md#4-收到回应后)处置：先读工作状态与既有确认，写出与本次有关的状态、变更及影响，再写缺口；单对话里已登记的完整产品基线覆盖这次范围、要改业务代码的（含缺陷、局部变更），动手前仍按下文写请求核一次，引基线、有变更的逐项填映射；进入或完成本节末段列的入口时再核，不通过只停该入口和依赖它的部分（CORE §5），未审的外部材料不作其他工作的依据（CORE §1）。没登记的人工确认（指 CORE §4 的真实回应，材料自称已审的不算）不当作产品基线，也不因此失效；团队接旧确认仍照[准入](../orchestration/PRODUCTION-ADMISSION.md#单对话p-1接入)。带本项目旧成果来、没有有效产品基线的，照[旧成果登记](BASELINE-ITEMS.md)。

新需求开始前、或进入下述入口时，按 [接入模板](intake-record-template.json)写请求，运行 `python3 matrix/base/tools/intake_gate.py --project . --request <请求.json> --check`。它给出阶段行各栏、结论和逐项缺件；交互展示见 [USER-INTERACTION](USER-INTERACTION.md#7-流程位置)。然后用同参数 `--record` 留不可改记录，把返回ref写入阶段状态的 `intake_basis`。

请求列实际 `role/current/scope`、带摘要及 `source:external|project` 的 `inputs`、当前 `outputs` refs，已有产品基线时用 `baseline` 引成功阶段的 `review_bundle`，或已闭合团队P-1的 `confirmation_receipt`，或旧成果登记的引用。变更逐项填 `changes`：`id/semantic_change`；未改语义的映射填 `mapping:{path,sha256,anchor}` 和专业 `mapping_reviewed_by`。用 `python3 matrix/base/tools/intake_gate.py --project . --ref <路径>` 取输入摘要；目录以 / 结尾，摘要覆盖其下文件。工具核已确认范围、字节与锚点，语义仍由专业负责；自报 ready 不构成许可。记录字段见[工具定义](tools/intake_gate.py)。

产品首阶段、D-1和研发各流程入口复核同一依据；完成时重记绑定当前全部产出版本的记录，团队派发另核实际输入；团队完成见[执行流程](../orchestration/TEAM-EXECUTION.md#任务源与资料)。无有效基线、语义变化或未映射项回产品；基线内全部映射且语义不变时走受影响的变更链，每项留小修差异；无基线的常设委托与明确省略见[写入控制](WRITE-CONTROL.md)。其他阶段关卡照常。协调与规则维护不属于业务接入。单对话在研发接入受阻期间收到推进要求，交付或结束本轮前运行同工具 `--project . --audit <拒绝记录路径>`。未核全就说明原因；查实后直说“研发接入仍受阻，发现提前写入〈路径〉，已停止继续修改”，给出可看的审阅材料，保留现场，不擅删、交付、验收或追认。同范围下次预检带出差异；放行登记时按当前文件逐项列入 inputs 待 E-1、E-2 审，或在请求的 discarded 列表填弃用文件的 path、sha256。完成关卡仍核记录。

## 步骤

1. 用 `python3 matrix/base/tools/stage_gate.py --project . --digest <成果路径…>` 取得 `artifacts` 与合并的 `artifact_sha256`。
2. 在本专业 `reviews/` 写JSON输入：`role`（登记的stage_flows.key）、`current`、`next`（相邻阶段，末步写complete）、`scope`（非空且不重复的范围数组）、`blockers:[]`、实际 `artifacts`，以及 `conversation_check` 路径。对话核对须含本次阶段箭头，见[反馈 §6](FEEDBACK-PROTOCOL.md)。人审节点另附 `request`、`response` 路径。
3. 按[写入控制](WRITE-CONTROL.md#2-接单与写权)选择封存入口。拒绝时暂停受影响范围，修复具体缺口；通过后保存完整返回值并更新工作状态，按[流程位置](USER-INTERACTION.md)告知。

有上游确认要求时，传 `upstream`（前段成功返回的 `upstream_state`）和 `upstream_bundle`（前段 `review_bundle`）。例如E-3接E-2.4，E-4接E-3.3；直接派后续子阶段也继承本流程的上游要求。

## 审阅节点的记录

有任务库时，实际答复先登记human_attention，再由公开stage_confirmation或human_review取得review_receipt并放入response JSON；不修改已交回的阶段状态。state、person等字段和调用顺序见[人工决定](../orchestration/TASK-REVIEW.md)。

- request：`request_id`、`role`、`stage`、`scope`、`artifact_sha256`、`display_evidence`（实际展示来源）、其实际文件摘要 `display_sha256`。展示文件须逐字等于发给人的那段回复，或由工具从会话记录取出；不得用转述。可附`display_ref`核对会话原文，缺或不可读记未核。
- response：同一 `request_id/scope/artifact_sha256`，`actor`、`choice:"confirm"`、`source`、完整 `quote`、同一 `display_sha256`、`message_sha256`，可用 `response_id` 定位完整消息。[证据格式](REVIEW-EVIDENCE.md#展示与完整答复)说明答复绑定与计算方式。离线[审阅页](tools/review.html)导出的回复同样需保留真实来源，缺字段明确补核，不能默认通过。
- 只有一个人且无名单时actor写user；有人员名单（含单人）写person并加person_id。按[团队 §3](../orchestration/TEAM.md)查本流程或上游决定权；发布决定只认项目级或release决定人。
## 做法档证据

- 状态写 `tone_contract:{path,version,sha256}`。默认覆盖全部活动；部分范围用 `practice_scope` 列活动ID，与 `scope` 集合相同。P-1一次合看覆盖全部档内范围，`tone_fit_review` 单列审前记录，见[方向样张](../orchestration/DIRECTION-SAMPLE.md)。
- `framework_requirements` 的entry用于派发；完成查entry与complete。`practice_evidence` 按共同条目/活动ID引用记录，例如 `{"appearance_target":{"race":{"path":"design/reviews/外观.json","sha256":"实际摘要"}}}`。普通JSON记录含单个 `scope`、当前 `tone_contract`、非空实际 `artifacts` 和[条目字段](tools/practice_profiles.py)；asset_anchors另附3–5个不同元素的refs `anchors`。
- 贴合JSON含 `outcome/checker/producer/mode/artifacts/viewport/capture/genre_fit/application_drift/copy_fit`。团队independent须真实实例及已分派检验、真实交回；same_instance仅实际单对话无团队配置时使用。人工回退用human。如实保留身份、缺口与结果；截图和人工回执按[证据格式](REVIEW-EVIDENCE.md)。
- 当前完成核验活成果、实际实现覆盖与绑定；成功才封存最小依赖闭包，返回各证据ref的 `bundle`、`review_bundle`、`upstream_state`。将返回的 `practice_evidence` refs原样带入后段。entry核封存记录和当前契约，正常删除弃用试做、在骨架上演进不使前段事实过期；当前成果改变仍须本阶段复核。快照不可覆盖或改写，契约变更重审受影响范围。

## 实现走查与例外

D-6有实现时交 `implementation_walkthrough` 与fit；纯设计先行可用 `implementation_handoff` 引用实际JSON `{delivery_kind:"design_only",basis,artifacts}`，artifacts等于当前阶段全部成果；有实现用implemented或不填，不得伪称无实现。走查字段、E-3.2消费D-6结果见[共同格式](REVIEW-EVIDENCE.md#实现走查)。实际操作记录见[证据格式](REVIEW-EVIDENCE.md#实际操作与时序)。

## 例外与限制

合并审照[审法](REVIEW-PLAN.md)，逐段记人的确认；用户明确免审或裁剪时，可在授权范围按[委托检查](DELEGATED-REVIEW.md)提供delegated_decision，核实际委托、范围、版本及独立检查，不记为人确认。跳步仍报告例外，不补造默认通过。缺文件、过期、范围不符、未答/部分答、缺核对及明确阻断均会被拒；文件齐备不等于专业质量通过。
