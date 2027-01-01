# Matrix-AI 0.46

中文专业 Agent skill 基座，含共同规则、前台与项目管理调度，和可逐个选装的专家。人决定专业、实例、职级和模型，各专业保留阶段、人审与成果。

## 包含什么

专业与安装后的目录职责见[具体说明](matrix/base/PACKAGE-CONTENTS.md)。

本包专家约定号为 2，自有专家按约定适配，变更时发布说明列出要重新适配的专业。

## 适用的宿主

本版不提供 Windows 支持。平台适配与运行能力以实际验证记录为准，有兼容代码不代表已受支持。

支持项目级 skill（带 frontmatter 的 SKILL.md）并读取项目说明文件的 Agent 宿主，不限模型。

确认节点用宿主的选项式提问工具，没有时用文本。跨角色的子任务或消息工具在项目的 `management/runtime/host.md` 中登记（见 `matrix/orchestration/RUNTIME.md`）。

平台接入先验收：受管创建、子代理限制与观察、工具白名单、身份传输、启动模型报告、用量逐轮或结束汇总、新会话接续；保存版本与实际回执。命令行工作者的 shell 可读取自己的运行凭据，因此该运行的模型可见。凭据仅绑定本次任务、到期撤销且不写日志。能力结果留项目运行登记，操作见[运行说明](matrix/orchestration/RUNTIME.md#4-启动检测与按需拉起)。

平台适配接口尚未实现。适配器声明记录格式、技能目录、已认证发话人（平台号、发话人号、认证方式）和写前判定（写文件或执行命令前由核心核准）。只认安装时本人登记的适配器，逐句定档。两项都有为“受控：平台认证发话人，写前判定”，只有发话人为“部分受控：写入只在交付时核”。其余看会话证据，无证据同外部程序驱动。`matrix-platform/1` 命令行不认证调用者，算外部程序驱动。Python principal 由宿主认证，远端 API 未排期。

## 安装

安装时告诉安装器两件事：

- `--skills-dir`：宿主发现 skill 的目录，两级相对路径，如 `.agents/skills`（默认）、`.claude/skills`。
- `--entry`：宿主自动读取的说明文件，如 `AGENTS.md`（默认）、`CLAUDE.md`，可重复。

两项成对写，如 `--skills-dir .claude/skills --entry CLAUDE.md`。

需 Python 3.10 以上。安装器遇异版（含 professional-agents-kit）写前即停。新装先预检：

```sh
python3 install.py --target "<项目路径>"
python3 install.py --target "<项目路径>" --apply
```

主框架必装，五个专家逐个选。先请人答预检的 `ask_first`，要的加 `--with 产品`，不装的加 `--without 质量`。以后补装、去掉见[选专家](matrix/base/PACKAGE-CONTENTS.md#选专家)。

### 升级

在宿主会话外的系统终端，从项目外新版包运行 `python3 -I -B matrix/orchestration/tools/upgrade.py --target "<项目>"` 看初页。

- 先把初页的专家讲给决定人：现装哪几个，可去掉或补上哪个，不答照旧。“没问过”的要问。答了的逐个加 `--with` 或 `--without`，每次都带。
- 排空任务、写权、租约，未明调用先对账。团队按原话暂停，停旧会话和调度。
- 加 `--person "<决定人>" --stopped 已停 --apply initial` 看最终页。备份默认在项目同级，`--backup-dir` 另指项目外。
- 沿用各端入口、技能目录和守卫。新启用加 `--guard-config` 指定下述项目配置，可重复。
- 决定人答“按清单升级”后把 initial 换成最终摘要，加 `--quote 按清单升级`。摘要变了重看。
- 中断用 `--status` 查号，把 apply 一项换成 `--resume <事务号>` 续做或 `--rollback <事务号>` 退回。恢复或首次业务写入后不可整退。
- 验过有缺项才问 098。续做加 `--choice 甲` 或 `--choice 乙`，乙核影响后再加 `--confirm 同意全部停工并补件`。
- 开新会话重读入口，各端按下文自检。安装完成不代表受控，原暂停由人恢复。

导入专家的运行器登记，按[平台接入](matrix/orchestration/PLATFORM-GUIDE.md)填写。

安装器复制主框架与选中专家的 skill 和 `matrix/`，只更新说明文件中的受管块。同版重装跳过不变文件，保留并列出改过的 `GUIDANCE-INDEX.md`，关键规则或 skill 改动认不出时写前停下，先人工合并。
首次按专业生成 `management/output-roots.json`，之后只经前台修改。保留任务库、配置、进度、工作区与成果。备份在 `management/install-backups/`，回执在 `management/install-receipt.json`。
守卫可选，只写项目配置，不改全局配置或会话权限，不代你信任钩子。

写入守卫默认附带 [Git 代办](matrix/base/GIT-CONTROL.md)。不装常驻钩子，人工在系统终端照常提交。脚本直推、宿主未信任或未重载可能漏拦且无记录。旧 Git 提交后才核，未核不推。本人可在会话外给安装命令加 `--git-control off` 停用，或 `--git-control on` 重认。

装完先自检，按正在用的宿主激活：

- Claude Code：守卫写入 `.claude/settings.json`，含 `SubagentStop`。当场生效，当轮自检，全权限也受管。
- Codex：守卫写进项目 `.codex/config.toml`。桌面版不弹信任窗：点输入框旁带黄点的钩子图标，在弹出的 Review hooks 里选中后信任，或到设置的钩子页（Hooks）信任；列表里没有，先点刷新（Reload hooks）。只信任命令里带 `write_guard.py` 的那条；要一次全部信任（Allow all、Trust all），先看清列出的每条都认得。没信任时守卫不运行、也不报错，以自检为准。信任后不必重开；自检不过，再重开并续接本对话一次后自检，决定和待办都保留。守卫定义变了，升级回执提示一次重信任。命令行全权限模式可能把运行目录自动记为可信并写进全局配置；安装与自检都不利用这一点。
- 组织管理员可用宿主的托管配置预先部署守卫；新对话在本入口自检通过后才算受控。
- 本项目要由宿主外部的程序（如 SDK 脚本）驱动时，安装加 `--allow-external-driver`（默认关）。开了，这类会话里的回复也能授予写权，档位写“外部程序驱动：不能区分人和本项目 Agent 起的子进程”，每次授予在交付时单独点名。只能在安装时由你本人在宿主会话之外选，在宿主会话里运行安装改这一项会被拒；代理替你操作电脑，或清掉宿主标记、让命令脱离宿主进程运行时分不出，见[写入控制 §9](matrix/base/WRITE-CONTROL.md#9-守卫边界与限制)。
- 关掉守卫：产品自己解决不了时（如宿主记录格式变了读不了，或续接认不出、每份正式文件都要确认），拒绝说明的最后一项会提到这条路。关掉（从项目宿主配置删去守卫钩子）后本项目回到未受控：确认前的提前写入拦不住，只在交付时列出；会话记录和台账不再受保护；重装守卫并自检后恢复。Agent 不替你改配置。

逐文件原子写入，可中断后重跑，不是全项目事务。

## 安装之后

**受控**：按安装步骤激活并自检。重载前只做产品、规划和只读的事。不启用也能用，依[阶段行规则](matrix/base/USER-INTERACTION.md#7-流程位置)显示档位，交付前按[写入控制](matrix/base/WRITE-CONTROL.md)点名。

装好后继续在这里说，这个对话就是前台。一个对话做得完的，按[单对话用法](matrix/base/MATRIX.md#3-单对话用法)兼任已确认的专业；团队由前台取回各角色结论；平台上前台单设，PM 和专家在后台按需启动。立项时前台可按项目描述推荐专业组合；全流程统筹可交给 matrix-project-management。

新需求先按 [接入检查](matrix/base/STAGE-GATES.md#新需求接入)运行 `intake_gate.py --check`，按逐项缺件推进，再用 `--record` 绑定依据。

- **已有成果、没有装过本包的项目**：让当前负责角色读取本角色 skill 和 `matrix/base/CORE.md`，本次范围有有效产品基线就从当前阶段继续，没有的照 `matrix/base/BASELINE-ITEMS.md` 列一页、由你答一次；保留有效确认与人的修改，已登记的只补受影响的范围，不重新访谈。
- **项目调整**：在各 skill 的 `GUIDANCE-INDEX.md` 或共用规则索引的"项目说明"列写补充、替换或停用（见 `matrix/base/GUIDANCE-RESOLUTION.md`）。
- **新建专业**：用 matrix-profession-builder，按 `matrix/base/PROFESSION-SPEC.md` 写登记、职级表与对照、技能和评测情境，用它的检查脚本核对，再重新生成总入口的专业目录。
- **多人参与**：在 `management/people.json` 登记参与的人及其决定权（格式见 `matrix/orchestration/TEAM.md`；可由你们的成员管理系统同步）。之后 PM 会把事项发给对应的人，并在 `management/views/` 生成全程计划表、项目总入口、群摘要、个人视图与专业组视图。仅个人独立项目可不建名单；受邀专业成员即使只有一人也按名单中实际权限判断。

## 按需加载

启动时只加载：说明文件中的入口块、当前角色的 SKILL.md、`matrix/base/CORE.md`、共用规则索引和本角色的 GUIDANCE-INDEX.md。其余指引按索引中的"何时读"打开；能力标准按二级能力逐份打开。

## 检验

发布说明列变化与限制。脚本通过不能代替真实体验验证，人工试用见 `BEHAVIOR-CHECKS.md`。有写权时，支持命令后钩子的宿主可放行认不全的 shell，显示“部分受控”。覆盖台账、伪造写入者或留底、改后还原及内部序号表等边界见[写入控制](matrix/base/WRITE-CONTROL.md#9-守卫边界与限制)，越界业务写入交付时点名。

## 多实例团队

负责人、执行者和工作流 PM 按 [项目任职](matrix/orchestration/TEAM-EXECUTION.md) 接入，共用专业核心与唯一任务源。负责人在委托内组织日常交付，真人保留关键判断和必要干预；没有团队配置时保持单实例方式。先核对实际宿主派发/接续能力和 [工具授权边界](matrix/orchestration/TOOL-ACCESS.md)，安装不启动服务或取得外部权限。

## 平台运行

配置本机调度命令、启动或停止运行时，读取[具体说明](matrix/orchestration/PLATFORM-SETUP.md)。
