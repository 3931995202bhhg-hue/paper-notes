# 字段字典 / Field dictionary

每个字段标注**由谁判定**：`机器` 指脚本可独立核验，`模型` 指需要阅读判断，`人工` 指必须人工确认。
评审可以用这一列区分"看起来对"和"确实可核"。

## `paper_card`

| 字段 | 类型 | 判定 | 取值与来源 |
| --- | --- | --- | --- |
| `title` | string | 机器 | 第一页最大字号段落，跨行标题自动续接；PDF 元数据仅作兜底 |
| `authors` | string[] | 机器 | 标题之后、摘要之前的短行；过滤邮箱/机构/URL |
| `year` / `venue` / `doi` | string | 模型 | 文本层常缺；模板字段保留，`null` 表示未报告 |
| `paper_type` | string | 机器 | 由标题与章节名判定：`empirical` / `review` / `dataset` / `theory` |
| `research_question` | string | 模型 | 摘要中"提出/关注/目标"句；须带 evidence |
| `data` | string[] | 模型 | 数据集、语料、样本量与划分；逐字取自原文 |
| `methods` | string[] | 混合 | 方法章节要点句（抽取）+ 精修 |
| `findings` | string[] | 混合 | 含数字与比较的结果句 |
| `conclusions` | string[] | 模型 | 结论章节的判断 |
| `limitations` | string[] | 模型 | 论文自述局限；`kind: stated` |
| `limitations_kind` | string | 机器 | `stated`（原文明确）/ `none_found`（未找到）/ `inferred`（模型推断，必须带 evidence 与理由） |
| `summary` | string | 机器 | 摘要前 3 句逐字拼接 |
| `references` | int | 机器 | 参考文献条目的近似计数（`[n]` / `(2020)` 模式） |

**边界**：`paper_type=empirical` 不代表论文一定是实证研究，只是一个路由标签；
若论文同时是综述与实证，写 `review` 并在 `uncertainty` 注明。

## `answers[]`

题目若提出具体问题（`case.json.questions` 或 `task.md` 里以 `?`/`？` 结尾的行），每题一条。
**答不出来就写 `not_reported`，不拿最像的段落凑数。**

| 字段 | 说明 |
| --- | --- |
| `id` / `question` | `Q1`… 与问题原文 |
| `answer` | 逐字取自原文的 1–3 句；`not_reported` 时为 `null` |
| `status` | `answered`（证据充分）/ `weak`（弱匹配，需人工确认）/ `not_reported`（论文未讨论） |
| `confidence` | 0–1，由检索分数换算；`structural_fallback` 固定 0.45 |
| `method` | `retrieval`（关键词/术语桥接检索）或 `structural_fallback`（概述类问题取摘要首句） |
| `matched_terms` | 命中的检索词，便于判断为什么选这段 |
| `checked_terms` | `not_reported` 时列出"全文确实没出现"的概念（如能耗、碳排） |
| `evidence` | 锚点 id，可回到页码与段落 |
| `pages` / `sections` | 答案所在页与章节，直接写进 `notes.md` 的引用 |

中文任务问英文论文是常态，检索会经 `BILINGUAL` 术语表把"方法/结果/局限/能耗"等映射到
英文线索词，再按问题意图限定章节范围（`INTENTS`）；两类都命中不了才判 `not_reported`。
脚本给的是**证据候选**，最终措辞可用 `judgments.answers` 覆盖（必须带 evidence）。

## `sections[]`

| 字段 | 类型 | 判定 | 说明 |
| --- | --- | --- | --- |
| `id` | string | 机器 | `S01`…，按论文顺序连续 |
| `title` | string | 机器 | 去掉编号后的章节名，与原文同名 |
| `full_heading` | string | 机器 | 含编号的原始标题行（如 `3.1 Pre-training BERT`） |
| `level` | int | 机器 | 编号深度：`1`、`1.1` → 2、`1.1.1` → 3；无编号标题按字号/字重定级 |
| `kind` | string | 机器 | `abstract` / `introduction` / `related_work` / `method` / `experiments` / `results` / `discussion` / `conclusion` / `limitations` / `references` / `appendix` |
| `page_start` / `page_end` | int | 机器 | 标题页与末段页 |
| `n_paragraphs` / `n_words` | int | 机器 | 规模，用于识别"标题下面没内容" |
| `status` | string | 机器 | `ok`（≥2 个要点）/ `thin`（1 个）/ `empty`（0 个） |
| `synopsis` | string | 机器 | 一句话摘要：本节目的 + 首条结果 + 结论，逐字拼接，不跨段改写 |
| `synopsis_kind` | string | 机器 | 目前恒为 `extractive`（若人工改写应标 `rewritten`） |
| `objective` | string | 混合 | 本节要解决的问题；优先"本节/本文/我们提出"句 |
| `key_points` | string[] | 混合 | 3–4 条，不与 objective/conclusion 重复 |
| `methods` | string[] | 混合 | 方法条件（模型、数据、超参、流程） |
| `results` | string[] | 混合 | 定量结果（数字 + 指标名 + 比较对象） |
| `conclusion` | string | 混合 | 本节收束句 |
| `limitations` | string[] | 模型 | 本节自述的局限 |
| `continuity` | object | 机器+模型 | `opens_with`（本节首句）、`previous_tail`（上节末句）、`link`：`explicit_reference` / `implicit` / `start` |
| `evidence` / `anchors` | string[] | 机器 | 本节引用的锚点 id |
| `extractive` | bool | 机器 | `true` 表示全为原文句子，未被模型改写 |

`continuity` 是"章节之间的承接关系"的机读投影：它不改写原文，只用两句逐字引文
说明"上一节停在哪、这一节从哪起"，因此可以直接核对。

## `knowledge_points[]`

| 字段 | 说明 |
| --- | --- |
| `term` / `canonical` | 原写法与归一键（小写、去空白），用于跨论文合并 |
| `kind` | `abbreviation` / `concept` / `method` / `metric` / `section_concept` |
| `statement` | 一句话说明；缩写给出展开式 |
| `aliases` | 同义词/缩写/全称，用于检索 |
| `section` / `page` / `anchor` | 出处 |
| `confidence` | 0–1；`0.8` 表示原文明确给出定义，`0.5` 表示由上下文匹配 |

术语冲突（同词不同义、同义不同词）不合并、不覆盖，两条都保留并在 `uncertainty` 标记
`kind: "term_conflict"`。

## `objects`

文本层里能识别到的图表，**只登记不解读**：没有进入文本层的图不会被描述。

| 字段 | 说明 |
| --- | --- |
| `figures[]` / `tables[]` | `{label, kind, page, caption, anchor}` |
| `label` | 如 `figure 3` / `table 2`，由题注前缀确定 |
| `caption` | 逐字题注（截断 400 字符），保留原始字符（不做 NFKC，避免 `ﬁ`→`fi` 破坏回链） |
| `anchor` | 指向该题注段落的锚点，可在 PDF 中定位 |

题注识别要求编号后紧跟 `:` / `：` / `.`，所以正文里"Figure 5 presents …"这类引用不会被误判成题注。

## `uncertainty[]`

| `kind` | 触发 |
| --- | --- |
| `stated_gap` | 论文未报告（无随机种子、无能耗等） |
| `anchor_failures` | 锚点核验未通过 |
| `unanchored_claims` | 精修内容没有 evidence |
| `term_conflict` | 术语冲突 |
| `input` | 多篇只读第一篇、缺少 case.json/task.md |
| `extraction` | 抽取层级降级或告警 |
| `blocked` | `unanswerable` 的具体原因 |
| `declared` | 模型/human 主动声明的其他不确定 |

## `provenance`

| 字段 | 说明 |
| --- | --- |
| `extractor` | `pymupdf` / `pdftotext` / `ocr` / `none` |
| `body_size` | 正文主字号，用于解释标题判定 |
| `warnings` | 抽取层告警原文 |
| `tier_note` | 该层级能提供什么精度的锚点 |
| `generated_at` / `elapsed_s` / `skill_version` | 复跑与对比所需 |
