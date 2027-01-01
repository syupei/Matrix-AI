# 旧成果登记

何时读：带本项目自己的旧成果来、没有有效产品基线时，有没有确认记录都照这里。他人交来或来路不清的，照[新需求接入](STAGE-GATES.md#新需求接入)。

1. 答前只摘录，不判断。旧成果与确认原件留原位（旧资料复制进来的也是），不放 external/。一个范围一份记录（[模板](baseline-items-template.json)），goal 目标、object 对象、behavior 行为、experience 体验、acceptance 验收五项各标一种：
   - confirmed：项目成果的 path、sha256、anchor（原句），和 prior：确认原件的 path、sha256、person、date、quote，及原件所写 subject（所指成果）、scope、version 原文。原件不是成果本身；
   - not_needed：材料写明本次不适用的 path、sha256、anchor；
   - missing：没有、没依据，或缺确认依据；conflict：有矛盾。
2. 按范围找决定人（TEAM §3；单人项目就是用户），一人一页、各答一次；有前台时 PM 备页、前台展示。运行 `python3 matrix/base/tools/baseline_items.py --project . --page <页> <记录…>`，每范围一段，并列原话所指成果、范围、版本与本次项，封存页与成果；对不上的、没留记录的列"缺确认依据"。原样展示，合成一次问：沿用哪些范围；单对话另问谁核：本对话、指定专家或人工待办。没答到的之后只列一行；"继续"不算沿用，只答谁核只记分工。
3. 答后产品逐项核所指与版本、漏列矛盾、够不够用、用不用得上；对不上的列缺，改了页上所列的只重展那一项。结论只作证据，单对话标 same_instance。用 `--register <请求>` 登记本人有权、同意、核过、没变的范围，引用写进接入请求的 baseline。其余回产品按阶段审（人要求才合并）；后来核过、没变的用同一答复再登记。
4. 无 missing 的可作研发前置，有的只供设计 D-1，别处不认；有 conflict 或没有 confirmed 的不登记。成果一改，只停引它的范围。不追认、不补签。
5. 等答时可写没冲突的准备稿，标"登记前不作依据"；不写业务代码、不完成阶段、不交接派发。人已授权的一次性试做照做：只为量一个数或比两种做法，用假数据，不接线上服务和登录，不留作业务代码。
6. 不含方向：进设计或研发前没有方向合同的，走真实 P-1 补看一次，可用现有界面，不免看、不倒填。

团队：intake_register（source=legacy）逐份 → human_attention（kind=confirmation、display 页、inputs 页的 artifacts、scope、resume_page，不带 intake_id）→ 答复登记用原消息文件的 messages 条目及 response_id，条目保留 id、person（实际发送人的名册 ID）和 text → 答后 master intake_review → intake_admit 带 resume。
