# Matrix-AI 0.41

一组中文专业 Agent skill 的基座，分三部分：所有 Agent 共同遵守的基础部分；项目管理、项目前台负责的调度部分；产品、内容设计与审读、交互与视觉设计、代码工程、质量工程等任务专家。每个专家以"专业标识"为岗位，可以由本包自带的技能担任，也可以换成你自己的 Agent。项目启动时由人决定用哪些专业，以及各专业几个实例、什么职级、用什么基座模型；每个专业保留自己的阶段、人审节点和成果，人始终掌握关键决定。小任务也可以不分实例，在一个对话里按各专业的要求完成。

## 包含什么

查找专业与安装后的目录职责时，读取[具体说明](matrix/base/PACKAGE-CONTENTS.md)。

## 适用的宿主

本版不提供 Windows 支持。平台适配与运行能力以实际验证记录为准；保留的兼容代码不代表平台已受支持。

适用于支持项目级 skill（带 frontmatter 的 SKILL.md）并读取项目说明文件的 Agent 宿主，不依赖特定模型。安装时告诉安装器两件事：

- `--skills-dir`：宿主在项目里发现 skill 的目录，必须是两级相对路径，例如 `.agents/skills`（默认）或 `.claude/skills`。
- `--entry`：宿主自动读取的项目说明文件，例如 `AGENTS.md`（默认）或 `CLAUDE.md`；可以重复指定多个。

宿主提供选项式提问工具时，确认节点会用它展示两个选项；没有时自动退回文本。跨角色的子任务或消息工具在项目的 `management/runtime/host.md` 中登记（见 `matrix/orchestration/RUNTIME.md`）。

平台接入先验收：受管创建、子代理限制与观察、工具白名单、身份传输、启动模型报告、用量逐轮或结束汇总、新会话接续；保存版本与实际回执。命令行工作者的 shell 可读取自己的运行凭据，因此该运行的模型可见。凭据仅绑定本次任务、到期撤销且不写日志。能力结果留项目运行登记，操作见 [运行说明](matrix/orchestration/RUNTIME.md#4-启动检测与按需拉起)。

## 安装

安装本包需要 Python 3.10 或更高版本。本包只装进新项目：项目里装有其他任何版本（包括更名前的 professional-agents-kit）时，安装器在写入任何文件前停止，不升级、不迁移。在本包目录运行，先预检再安装：

```sh
python3 install.py --target "<项目路径>"
python3 install.py --target "<项目路径>" --apply
```

指定宿主约定的例子：

```sh
python3 install.py --target "<项目路径>" --skills-dir .claude/skills --entry CLAUDE.md --apply
```

导入专家的运行器登记，按[平台接入](matrix/orchestration/PLATFORM-GUIDE.md)填写。

安装器会：

- 复制本包的 12 个 skill 与 `matrix/`；在说明文件中写入或更新一个受管入口块，块外内容原样保留。
- 在同一项目里重复安装同一版本时，没有变化的文件不改动；项目改过的指引索引（各 skill 的 `GUIDANCE-INDEX.md` 与共用规则索引）原样保留并在结果中列出，供人对照合并。
- 发现关键共同规则（`CORE.md`、`USER-INTERACTION.md` 等）或 skill 文件被改过且无法识别时，在写入任何文件前停止，先人工合并。
- 不修改项目数据和成果：`shared/`、`exchange/`、各专业工作区，以及 `management/` 里的任务库、配置与进度；原文件备份在 `management/install-backups/`，回执在 `management/install-receipt.json`。

逐文件原子写入，可以中断后重跑，但不是全项目事务。

## 安装之后

新需求先按 [接入检查](matrix/base/STAGE-GATES.md#新需求接入)运行 `intake_gate.py --check`，按逐项缺件推进，再用 `--record` 绑定依据。

- **新项目**：要团队或统筹的，先决定用哪些专业、多大规模。可以请 matrix-front-desk 按项目描述和专业登记推荐组合，由你决定；需要全流程统筹时说"请用 matrix-project-management 统筹这个项目"。
- **单对话**：只想在一个对话里完成小任务时，说明使用本技能包；模型按 `matrix/base/MATRIX.md` 的单对话用法，按各专业的要求工作，不先问整套配置（产品照 CORE §7），并如实标注"同一实例检验"。
- **已有成果、没有装过本包的项目**：让当前负责角色读取本角色 skill 和 `matrix/base/CORE.md`，本次范围有有效产品基线就从当前阶段继续，没有的照 `matrix/base/BASELINE-ITEMS.md` 列一页、由你答一次；保留有效确认与人的修改，已登记的只补受影响的范围，不重新访谈。
- **项目调整**：在各 skill 的 `GUIDANCE-INDEX.md` 或共用规则索引的"项目说明"列写补充、替换或停用（见 `matrix/base/GUIDANCE-RESOLUTION.md`）。
- **新建专业**：用 matrix-profession-builder，按 `matrix/base/PROFESSION-SPEC.md` 写登记、职级表与对照、技能和评测情境，用它的检查脚本核对，再重新生成总入口的专业目录。
- **多人参与**：在 `management/people.json` 登记参与的人及其决定权（格式见 `matrix/orchestration/TEAM.md`；可由你们的成员管理系统同步）。之后 PM 会把事项发给对应的人，并在 `management/views/` 生成全程计划表、项目总入口、群摘要、个人视图与专业组视图。仅个人独立项目可不建名单；受邀专业成员即使只有一人也按名单中实际权限判断。
- **运行方式**：多人或中型以上项目，建议主对话使用 matrix-front-desk。它启动时检测宿主能否创建子 Agent，经你一次授权后，在各角色第一项任务就绪时为它创建子 Agent；主对话只保留问询与结论。宿主不支持时在主对话里切换角色。要让工作在你不在时也接着推进，用下面的平台运行。

## 按需加载

启动时只加载：说明文件中的入口块、当前角色的 SKILL.md、`matrix/base/CORE.md`、共用规则索引和本角色的 GUIDANCE-INDEX.md。其余指引按索引中的"何时读"打开；能力标准按二级能力逐份打开（每份一千多字），不整体加载。

## 检验

发布说明介绍本版的功能变化、使用注意与已知限制。`BEHAVIOR-CHECKS.md` 列出需要在真实项目中观察的行为，供人工试用时对照；执行角色不需要预读它。格式、安装和脚本测试通过，不代表 Agent 的实际判断与体验质量已经过验证。

## 多实例团队

负责人、执行者和工作流 PM 按 [项目任职](matrix/orchestration/TEAM-EXECUTION.md) 接入，共用专业核心与唯一任务源。负责人在委托内组织日常交付，真人保留关键判断和必要干预；没有团队配置时保持单实例方式。先核对实际宿主派发/接续能力和 [工具授权边界](matrix/orchestration/TOOL-ACCESS.md)，安装不启动服务或取得外部权限。

## 平台运行

配置本机调度命令、启动或停止运行时，读取[具体说明](matrix/orchestration/PLATFORM-SETUP.md)。
