# 自带专家接入

核[审阅点](PRODUCTION-ADMISSION.md)，接口见[guide](PLATFORM-GUIDE.md)。包只放方法与薄入口，引用[证据格式](../base/REVIEW-EVIDENCE.md)。

导入入口先读共同底线，交付按[共同成果链接规则](../base/REVIEW-RESPONSE.md#6-成果链接)逐份回读，不新增阶段记录或适配项。

## 接入与处置

`manifest.json` 记[约定修订号](../base/PROFESSION-SPEC.md#阶段共同要求与导入兼容)。[登记与派发](PRODUCTION-ADMISSION.md#登记与派发)不替代准入、独审及启用。答复交代结论、失败包处置和修订包验证，缺材料标待取得，不声称已保存或停用。

1. 前台保留地址、别名、原话交PM。按management/expert-professions.json人工预置类别、专业登记与实例授权核对；工具不创建类别。专业、包、模型、运行器分别登记。
2. 固定Git提交与入口子目录，expert.prepare仅经HTTPS拉取且拒重定向；锁外获取后重核授权和预置。拒归一化冲突路径；保留source及摘要，不执行原包脚本、hooks、插件或安装器。入口不明时合批询问。
   子目录限1,000文件、32 MiB（含全部跟踪文件）。超限报累计件数与字节，缩目录或移无关件。adapt方法另限4 MiB。
3. 读实际入口、许可、依赖和目录；expert.adapt保存METHODS、薄入口及REVIEW。原文留source/审计，运行不加载其指令。许可、依赖或义务未决记unresolved；缺有效review_points在adapt即blocked。
4. 准入启动与运行器证据见[平台接入](PLATFORM-GUIDE.md)。候选只用于该准入任务。用已授权运行器和独立实例真实准入、独审，再expert.validate。无实际写隔离或验证未成时保持待接入。失败包与证据保留、不可启用；已启用的以expert.disable记原因。修订另建版本重验，不覆盖失败版本。
5. 验证有效后expert.enable带决定人与真实quote，只使包可选。PM再按有效授权配置绑定、derive稳定实例ID并派活。验证、启用、绑定分别记录；范围扩大由人决定。

## 目录与实例

预置matrix-expert-professions/1含configured_by、authorization、professions，由可信平台维护。配置含expert:{id,version}、runner、aliases；别名数等于count，省expert为内置。别名去首尾空白、英文大小写不敏感，中文及内部空格保留；rename_instance留旧名，拒重名及历史名。resolve_instance后按稳定ID派发。

experts/<id>/<version>/保留manifest.json、ENTRY.md、METHODS.md、REVIEW.json、source/；验证后更新须新版本，实例保持原绑定。私稿在实例workspace/private/，候选在public/，经负责人检验采用到正式源。private是用途，不承诺读保密；实际隔离保护任务库、配置、其它实例与包。

## 逐阶段映射与验证

REVIEW含reviewer、source_entry、license、preserved_methods、directory_changes、dependencies、master审阅点。从目标专业framework_contract取全部requirements及定义版本，逐条映射stage/requirement/source:{path,section}/adapted_method/records；源缺项用source:null＋supplement。缺项、重复、未知或未满足记冲突，未触发阶段仍保留做法。内置、导入共用同专业同阶段关卡。

各登记阶段含handover_origin映射，records为artifacts，pre_review_check取该定义的submission；按[共同底线§1](../base/CORE.md#1-优先级)处理交接来源。任务交回与阶段完成使用同一检查，旧契约须重新适配；此项机械检查不代替专业分析，也不能单独作为专业准入验证的成功场景。

专业登记的delivery_requirements是按阶段必交的[成品影响与验收记录](../base/DELIVERY-RECORDS.md)，不由游戏做法档触发；映射ID如delivery.product_impact/1，records指delivery_records对应键。旧契约摘要失效须新版本重适配。适用该义务的导入专家，真实validate场景至少完成一项新交付义务；没有该义务的专业不强套。报告逐项区分已测/未测，不以一次场景代全部验证。

入口的intake_basis映射须含定义中的pre_review_check及条件来源解析；专业登记只绑定阶段ID，不给其它阶段强套P-1。接入规则只见[单对话接入](PRODUCTION-ADMISSION.md#单对话p-1接入)。validate重核实际入口记录并试缺记录反例；gate_receipt.entry单列入口已测，completed只列本阶段产出。接入来源的正反例还须在D-1场景实际验证，P-1准入通过不代替接入验收。产品、设计与代码工程旧映射须按新契约重适配；引旧成果登记的，另试换到未覆盖范围的反例。

质量专家的delivery.acceptance_package/1映射须带定义中的pre_review_check：对应Q-4完成阶段、practice_receipt及交回核对。缺声明则adapt阻断；契约变化须重适配，启用实例的交接也复核。准入范围与单对话路径只见[QA验收包交接](PRODUCTION-ADMISSION.md#qa验收包交给发布准备)。

控制器在领取时绑定候选包和实例运行器，记录实际启动、交回、成功退出。成果、stage_state及依赖分别溯源生产者的可信交回；确认及历史快照核权威DB，不信工作区伪登记。两生产者组合用[scenario_view](EXPERT-SCENARIO-VIEW.md)，不冒作者原件。

独审沿原任务checker及等级、模型、独立性要求：分派→purpose=check→started→review交回checker public证据→exit。证据须比启动时review_baseline新建或改变，预放报告不算。报告含run_id/model/runner/methods_sha256/passed/review_run_id；checks三项method_preservation/write_isolation/handoff_contract各含passed与证据。tested_requirements/untested_requirements为{stage,requirement}列表，按实际gate与当前契约差集核对。

framework_scenario含stage_state、contract_sha256、mapping_sha256、reviewer、readback。组合view用author_stage:{path,sha256}指定作者交回模板、fit:{path,sha256}指定本次checker贴合记录；控制器不能换选。独审回读原文、适配方法、成果、交回与适用图像，说明质量及未测范围；模型边界见[适配](MODEL-FIT.md)。

expert.validate的evidence含runner/report/source_sha256（METHODS摘要），可附scenario_view。工具核真实DB的运行、review事件及字节，重跑共同关卡。作者自签、自填passed、只有exit或模拟启动均不足；测一个阶段不认证整个专业。

首次通过封存management/expert-validations/<id>/<version>/<author-run-id>/。manifest.validation保存bundle、author_run_sha256、review_receipt；DB的expert_validation（id=<id>/<version>）锚定bundle与receipt_sha256，不能重封存替换。enable/bind/派发核快照、DB锚点和当前methods/package/mapping/contract；public演进可继续，改快照或receipt失效。

D-4映射含pre_review_check（submission第6版：锚点审看前取回执，审看页与交付材料列为成果，采集回执单独核验，unmet可审不可放行）。旧包重做适配；adapt与gate统一检查，见[共同对照](../base/ASSET-COMPARISON.md)。

复盘两种情境均核[R-1 映射、独审和人答](TASK-INCIDENTS.md)，通用凭据不够。

## 迁移

接生产任务的阶段须映射接单回执（含只接单的 E-1），写业务文件的阶段另映射写权授予，独审按每件业务成果回读获权后写成的版本凭证，在途执行受变更影响时交停工凭证。回传不了的整包不启用。适配时可用 `stages` 声明承接阶段，仅核验这些阶段的义务并派发范围内的任务；未声明时按完整专业处理。契约摘要变更的绑定标记“待适配”，保留历史且不得领取新任务。

专业契约templates.tone_contract绑定唯一matrix/base/tone-contract-template.md及SHA。模板、记录版本或关卡变化改变framework_contract摘要，须新版本重适配准入；旧验证不能补签新义务。保留旧源、映射和验证，只登记受影响绑定及补验任务，不覆盖或批量补签。P-1通过仍如实列其它阶段未测。单包失效仅阻关联条目；全局配置错误仍拒绝，无关专业或仅内置方法更新不牵连有效绑定。

运行映射含承接范围内各阶段的runtime_accountability/1，entry/complete定义只取runtime_state.py；不复制阈值。REVIEW.runtime_review逐文件列path/sha256/finding/basis及reviewer，覆盖源包全部字节；完整审阅后才能标no_orchestration，不靠关键词判无编排。内部编排标managed_tasks，task_decision写request/authority/result，adapted_method定位METHODS原句；改不成标unresolved，禁止准入与启用。工具核覆盖和映射，不证明语义判断。

独审核原方法、受管任务决定及实际宿主子运行；validate保存运行入口正例及未登记运行反例，单对话如实记same_instance，unknown不伪造原生空清单。旧契约失效仅挡关联绑定新派发，保留原版本与证据，另建版本重新适配、准入和启用；在途运行到安全边界交接，不批改旧成果。实际已测/未测范围照实记；共同运行记录不能单独证明专业准入成功。

查询已导入的版本与绑定，可运行 `python3 matrix/orchestration/tools/expert_packages.py --project .`。清单只供核对，放行仍走原关卡，是否重导由人决定。

## 升级以后

只变总包号，约定与固定摘要仍符就照用。依据不明或约定变更，相关实例等人决定适配和重验。导入运行同核维护态与代次。
