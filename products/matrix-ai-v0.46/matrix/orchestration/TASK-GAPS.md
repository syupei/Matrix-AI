# 专业缺口

何时读：登记、决定或关闭专业缺口。调用前置与其余操作见[原入口](TASK-TOOL.md)。

## 专业缺口

需要的专业在项目里没有设立时（[CORE](../base/CORE.md) §7），登记缺口，由人选择。编号 G-001 起由工具分配；任务以可选字段 `gap` 关联（create、update 可写），缺口关闭前改掉须带有权的 `person` 与 `quote`。`status` 的 `gaps` 列出缺口与关联任务。

- `gap_open`（PM、前台，或所列任务的 owner、manager）：`domain`（领域，或专业的 ID、名称）、`kind`（not_in_kit 本包没有；not_set_up 项目里没有在用实例，或安装时没装这个专家）、`why`、`qualification`、`risk`，可带 `task_ids`。该领域已有常设选择时不再问人，返回 `existing` 与 `choice`，照此执行：self 挂到原缺口（风险更高时重新问）；expert、human 另建沿用该选择的缺口（`record`），各自交付、关闭。
- `gap_decide`（PM 或前台）：`gap,expected_revision,choice`（expert/self/human）、`person,quote`，expert 另带 `expert`（专家 Agent 或人的名称、地址），`standing` 默认 true，人说了只管这一份时传 false。person 须对每个关联任务有决定权，无关联任务时为项目级决定人。可以改选；human 给关联任务加"现在等人处理"的条目。
- `gap_close`：只用于expert、human，传gap、expected_revision、source、evidence（数组）。两者仅PM或前台登记实际收到的交付。工具核记录者和来源，不能认证真实作者；保留实际答复/交付来源，不由合成者自填人工或外部专家身份。登记后去掉等人条目。
- 人选补装的：装好、开新会话并设好实例后，用 update 带人的原话去掉任务的 `gap`，再照常派。
- 缺口未选择，或 expert、human 未关闭时，关联任务不能开工、交出或完成；选 self 的可以做，交出与完成时 evidence 须有一条含"非{领域}专家产出，未经具备资质的人审定"。任务列表、人审点汇总、计划表与群摘要显示缺口。

## 方向样张的 self 接续

缺口关联未关闭的方向里程碑且人已选self时，PM用create登记代做任务：stage指该里程碑、gap指该缺口；outputs恰为[方向工具](DIRECTION-TOOL.md)中该缺失专业的贡献路径（设计另含preview），inputs/dependencies仅为对应前置分件/任务；产品简报使用已准入简报。执行者和检验者须已登记且独立，执行者不能兼方向贴合或任务检查员。不能借此派任意业务或另一方向的任务。

任务交回带非专家标签，经检验关闭后，用direction_resolve_gap带task_id采用；仍需独立贴合和原P-1合看。合看正文列出代做分件路径与该标签；产出归真实执行者，不能记成外部专家。人改选expert/human后，旧self任务不能继续启动或采用；已有采用也须按当前选择重新处理。
