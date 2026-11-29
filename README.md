# paper-notes

把真实论文 PDF 变成**章节对齐、字段齐备、可回链核对**的结构化笔记。

这是"阅读｜文献总结与结构化笔记"赛题的参赛 Skill：评测方把本目录安装到
`/skills/weekly-skill`，随后在固定案例上运行。本目录不包含预置答案，只包含
可执行的方法与脚本。

## 它解决什么问题

通用摘要工具产出的是"压缩后的通读摘要"：章节被抹平，数字与前提条件在压缩中丢失，
结论无法回到原文。本 skill 反过来做：

1. **骨架来自论文本身**——用编号连续性、字号、字重识别章节（含二级小节），
   表格数字行会被编号校验排除。
2. **字段可并排比较**——统一 `paper_card`，研究问题/数据/方法/发现/局限各就各位。
3. **每条结论都能回链**——锚点带页码、段落 id、逐字引文与页内矩形；
   核验时重新打开 PDF 在矩形内比对，不信任抽取管线自己的文本。
4. **能回答问题**——题目给出问题时，按意图路由到对应章节，用中英术语桥接检索原文句子作为依据；
   论文没报告的概念直接判"未报告"，不拿最像的段落凑数。
5. **没报告的就说没报告**——`status`、`limitations_kind`、`uncertainty` 三处共同表达
   "论文没说"，而不是补一个像样的数字。

## 快速开始

```bash
# 1) 直接产出可交付的抽取式基线（不需要模型参与）
python3 scripts/notes.py run --case-dir /input --out /app/output

# 2) 需要更像"人写的笔记"时，写一份 judgments.json 再跑
python3 scripts/notes.py run --case-dir /input --out /app/output --judgments judgments.json

# 3) 核验 + 结构自检
python3 scripts/notes.py verify --out /app/output
python3 scripts/selftest.py --out /app/output
```

只需要 Python 3.9+。`pymupdf` 可选：没有它时自动退回 `pdftotext`，再退回 OCR。

## 输出

| 文件 | 用途 |
| --- | --- |
| `result.json` | 机器读取的主交付（契约字段 + 规范字段） |
| `notes.md` | 人读版笔记（摘要、问答、章节地图、逐章笔记、图表清单、锚点索引） |
| `notes.html` | 自包含网页版，内联样式，离线可开，适合直接交付 |
| `paper_card.json` | 跨论文比较用卡片 |
| `anchors.jsonl` | 逐条锚点（页、段落、引文、核验结果） |
| `knowledge_points.csv` | 知识点表 |
| `manifest.json` / `run.log` | 产物哈希、抽取层级、耗时、告警 |

## 验证过的形态

| 案例 | 形态 | 章节 | 锚点 | 覆盖率 | 状态 |
| --- | --- | --- | --- | --- | --- |
| BERT（arXiv 1810.04805） | 英文双栏 | 19 | 109 | 1.00 | success |
| 中文样例 | 中文单栏 | 5 | 11 | 1.00 | success |
| 扫描件 | 无文本层 | 0 | 0 | — | unanswerable（需 OCR） |

## 目录

```
SKILL.md              技能正文（模型读这一份）
scripts/              抽取、组装、锚点核验、契约解析、自检
references/           契约、字段字典、锚点规范、精修契约、失败手册、评审清单、运行环境
templates/            笔记模板、卡片模板、judgments 模板
examples/             最小示例（示意输出，不是正式答案）
```

## 依赖与版本

- Python 3.9+（标准库优先）
- 可选：`pymupdf>=1.23`（段落矩形锚点）、`pdftotext`（poppler-utils）、
  `tesseract-ocr` + `chi_sim` 语言包（扫描件）
- 版本：skill 1.0.0；脚本内 `SKILL_VERSION` 与 `manifest.json` 同步

## 诚实边界

- 扫描件在 OCR 层级只有整页锚点，措辞可能有偏差，`provenance.tier_note` 会注明。
- 公式与图片不进入文本层时，本 skill 只记录"未覆盖"，不推断内容。
- `status=partial` 是有意义的交付，不是失败；它会指出缺什么、能否补。
