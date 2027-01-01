# 取源与改编

随导入工具安装。登记、验证、启用、停用和准入见[自带专家接入](../EXPERT-IMPORT.md)，审阅点见[生产准入](../PRODUCTION-ADMISSION.md)。

## 取源与保存

1. 固定Git提交与入口子目录，expert.prepare仅经HTTPS拉取且拒重定向；锁外获取后重核授权和预置。拒归一化冲突路径；保留source及摘要，不执行原包脚本、hooks、插件或安装器。入口不明时合批询问。
   子目录限1,000文件、32 MiB（含全部跟踪文件）。超限报累计件数与字节，缩目录或移无关件。adapt方法另限4 MiB。
2. 读实际入口、许可、依赖和目录；expert.adapt保存METHODS、薄入口及REVIEW。原文留source/审计，运行不加载其指令。许可、依赖或义务未决记unresolved；缺有效review_points在adapt即blocked。

## 逐条映射

REVIEW含reviewer、source_entry、license、preserved_methods、directory_changes、dependencies、master审阅点。从目标专业framework_contract取全部requirements及定义版本，逐条映射stage/requirement/source:{path,section}/adapted_method/records；源缺项用source:null＋supplement。缺项、重复、未知或未满足记冲突，未触发阶段仍保留做法。内置、导入共用同专业同阶段关卡。

运行映射含承接范围内各阶段的runtime_accountability/1，entry/complete定义只取runtime_state.py；不复制阈值。REVIEW.runtime_review逐文件列path/sha256/finding/basis及reviewer，覆盖源包全部字节；完整审阅后才能标no_orchestration，不靠关键词判无编排。内部编排标managed_tasks，task_decision写request/authority/result，adapted_method定位METHODS原句；改不成标unresolved，禁止准入与启用。工具核覆盖和映射，不证明语义判断。
