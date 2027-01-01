# Matrix-AI

一组中文专业工作方法与协作规则，包含共同基础、项目管理与前台，以及产品、内容设计、交互与视觉设计、代码工程、质量工程和复盘等专业。可在单个对话中使用，也可按项目需要配置多个专业实例；用哪些专家、AI 做到哪一步来问你，都由你选，关键决定由人掌握。

[下载 Matrix-AI 0.46](https://github.com/syupei/Matrix-AI/releases/tag/matrix-ai-v0.46) · [本版变化与已知限制](release-notes/matrix-ai-v0.46.md) · [版本目录](releases.json) · [下载核对](SHA256SUMS)

## 安装与开始使用

完整包与可阅读的规则、技能、模板及运行脚本位于 [products/matrix-ai-v0.46/](products/matrix-ai-v0.46/)。请先阅读 [START](products/matrix-ai-v0.46/START.md)。需要 Python 3.10 或更高版本；本版不提供 Windows 支持。

将完整包解压后，在包目录运行：

```sh
python3 install.py --target "<新项目路径>"
python3 install.py --target "<新项目路径>" --apply
```

默认装上全部五个专家，也可以只装用得到的，以后再补装或去掉，写法见 START。先预检再安装。安装不会启动任务，也不代表批准业务成果。已装有其它版本的项目，安装会在写入前停止，请按 [START 的升级一节](products/matrix-ai-v0.46/START.md)先看升级清单，由你决定后再升级；哪些旧版可以升级，以清单给出的结论为准。

安装后，可先请项目前台按项目描述推荐专业组合，由你决定；小任务也可以在一个对话中按各专业要求完成。各专业保留自己的阶段、审阅点和交付要求。

## 使用注意

请阅读[本版说明中的使用注意和已知限制](release-notes/matrix-ai-v0.46.md)。新需求的接入检查、已有确认的接续、团队模式的平台接入验收，以及关键风险与发布决定仍需要人工把关。本版不提供美术专业与图像生成接口。

## 旧版本

[已发布版本](https://github.com/syupei/Matrix-AI/releases)及 `packages/` 中已有的产品资料保留原样；下载对应版本时，请使用相应说明与核对信息。
