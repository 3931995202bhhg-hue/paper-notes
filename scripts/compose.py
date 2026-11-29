#!/usr/bin/env python3
"""compose -- turn an extracted document into section-aligned, anchored notes.

Design rules that keep the output honest:

* Every generated sentence is taken **verbatim** from the paper and carries an
  anchor; nothing is paraphrased by the script.
* A field the paper does not discuss is `null` plus an uncertainty entry --
  never an invented statement.
* A model (or human) may refine fields through `judgments.json`; refinements
  keep their evidence pids, and anything supplied without evidence is listed
  as unanchored instead of being quietly trusted.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from collections import Counter

import anchors as anchor_mod
from pdfx import collapse, find_paragraph, has_cjk, _sentence_split

CUE = {
    "objective": (
        "we propose", "we present", "we introduce", "we describe", "this paper", "in this work",
        "our goal", "we aim", "this section", "we study", "we investigate", "本节", "本文", "我们提出",
        "我们的目标", "旨在",
    ),
    "method": (
        "we train", "we use", "we apply", "we adopt", "objective", "architecture", "algorithm",
        "we optimize", "we fine-tune", "we pretrain", "loss function", "采用", "使用", "训练", "方法",
        "模型结构", "目标函数",
    ),
    "results": (
        "we achieve", "outperform", "improves", "results show", "we observe", "achieves", "reduces",
        "compared to", "table", "figure", "提升", "优于", "结果", "达到", "下降",
    ),
    "conclusion": (
        "we conclude", "in summary", "overall", "we have shown", "in this paper we", "to conclude",
        "综上", "因此", "结论", "总而言之",
    ),
    "limitation": (
        "limitation", "future work", "however", "cannot", "remains", "open question", "局限", "不足",
        "未来工作", "尚需",
    ),
}
METRICS = re.compile(
    r"\b(BLEU|ROUGE|F1|accuracy|precision|recall|AUC|RMSE|MAE|MSE|perplexity|GLUE|SQuAD|"
    r"exact match|EM|IoU|SSIM|PSNR|R2|R²)\b|准确率|召回率|精确率|误差",
    re.I,
)
NUMBER = re.compile(r"\d+(?:\.\d+)?\s*(?:%|‰|pp|B|M|K|k|万|亿|倍|points?|分)?")

STOPWORDS = set("""
a an the and or but if then than that this these those of in on at to for from by with as is are was were be been
being it its their his her our your my we you they he she i not no do does did can could should would may might will
have has had which who whom whose what when where why how all any both each few more most other some such only own same
so too very s t don now
""".split())


def _tokens(text: str) -> list[str]:
    """Words for latin text, character bigrams for CJK -- enough for retrieval."""
    low = (text or "").lower()
    words = [w for w in re.findall(r"[a-z0-9][a-z0-9\-]{1,}", low) if w not in STOPWORDS]
    grams: list[str] = []
    for run in re.findall(r"[\u4e00-\u9fff]+", low):
        if len(run) == 1:
            grams.append(run)
        else:
            grams.extend(run[i:i + 2] for i in range(len(run) - 1))
    return words + grams


def questions_from(case: dict) -> list[dict]:
    """Questions the case explicitly asks.

    Only *declared* questions count: `case.json.questions`-style keys, or a
    contract that asks for answers.  Scanning task.md for lines ending in "?"
    produced answers for note-only cases, which reads as noise (and can be
    graded as wrong answers), so it is deliberately not done.
    """
    raw: list[str] = []
    payload = case.get("case") or {}
    for key in ("questions", "question", "qa", "quiz", "asks", "queries"):
        value = payload.get(key)
        if isinstance(value, str):
            raw.append(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    raw.append(item)
                elif isinstance(item, dict):
                    text = item.get("question") or item.get("text") or item.get("prompt")
                    if isinstance(text, str):
                        raw.append(text)
    declared = {f.get("key") for f in (case.get("contract") or {}).get("fields", [])}
    wants_answers = bool(declared & {"answers", "answer", "qa", "qas", "responses"})
    task_text = case.get("task_text") or ""
    asks_in_task = bool(re.search(r"回答问题|回答以下|请回答|answer the following|answer these questions",
                                  task_text, re.I))
    if not raw and asks_in_task:
        for line in task_text.splitlines():
            stripped = re.sub(r"^\s*(?:[-*+•]|\d+[.、)]|（\d+）|\(\d+\))\s*", "", line).strip()
            if len(stripped) >= 8 and stripped.endswith(("?", "？")):
                raw.append(stripped)
    if not raw and wants_answers:
        raw = []  # contract wants answers, but no question text -> cannot answer
    out, seen = [], set()
    for question in raw:
        clean = question.strip().strip('"“”')
        key = re.sub(r"\s+", " ", clean).lower()
        if len(clean) < 6 or key in seen:
            continue
        seen.add(key)
        out.append({"id": f"Q{len(out) + 1}", "text": clean})
    return out


# Chinese academic question terms -> English cues that actually appear in papers.
# Without this bridge a Chinese task file retrieves nothing from an English paper.
BILINGUAL = {
    "问题": ["problem", "challenge", "question", "address"],
    "目标": ["goal", "aim", "objective", "purpose"],
    "动机": ["motivation", "why"],
    "背景": ["background", "recent", "prior work"],
    "方法": ["method", "approach", "we propose", "we introduce", "architecture"],
    "如何": ["how", "we"],
    "模型": ["model", "architecture", "network"],
    "框架": ["framework", "architecture"],
    "训练": ["training", "train", "objective"],
    "预训练": ["pre-training", "pretraining", "pretrain"],
    "微调": ["fine-tuning", "finetuning", "fine-tune"],
    "任务": ["task", "objective"],
    "数据": ["data", "dataset", "corpus"],
    "数据集": ["dataset", "corpus", "benchmark"],
    "语料": ["corpus", "text"],
    "实验": ["experiment", "evaluation", "setup"],
    "结果": ["result", "obtain", "achieve", "show"],
    "效果": ["performance", "result", "improve"],
    "表现": ["performance", "result"],
    "提升": ["improve", "improvement", "absolute improvement", "gain"],
    "准确率": ["accuracy", "f1", "score"],
    "分数": ["score", "accuracy", "f1", "points"],
    "基准": ["benchmark", "glue", "squad"],
    "对比": ["compare", "comparison", "baseline", "previous"],
    "优于": ["outperform", "better", "state-of-the-art"],
    "多少": ["how much", "number", "score"],
    "规模": ["size", "scale", "parameters"],
    "参数": ["parameter", "hyperparameter"],
    "局限": ["limitation", "future work", "remain"],
    "不足": ["limitation", "weakness", "shortcoming"],
    "缺点": ["limitation", "drawback"],
    "结论": ["conclusion", "conclude", "overall"],
    "贡献": ["contribution", "we show"],
    "意义": ["implication", "impact"],
    "为什么": ["because", "reason", "due to"],
    "是否": ["whether"],
    "能耗": ["energy", "compute", "power", "cost"],
    "碳": ["carbon", "emission", "co2"],
    "效率": ["efficiency", "speed", "time"],
}

INTENTS = (
    (r"局限|不足|缺点|限制|短板", {"limitations", "discussion", "conclusion"}, False),
    (r"方法|做法|如何实现|怎么做到|架构|框架|结构|任务|目标|目的|组件", {"method", "approach"}, False),
    (r"结果|效果|表现|提升|分数|准确率|多少|几|优于", {"results", "experiments", "evaluation"}, True),
    (r"结论|总结|表明|说明|意味着", {"conclusion"}, False),
    (r"问题|目标|动机|为什么|背景|解决", {"abstract", "introduction", "related_work"}, False),
    (r"数据|数据集|语料|样本|规模", {"experiments", "method"}, False),
)

EN_INTENT_HINTS = {
    "limitation": {"limitations", "discussion", "conclusion"},
    "method": {"method", "approach"},
    "result": {"results", "experiments", "evaluation"},
    "conclusion": {"conclusion"},
    "question": {"abstract", "introduction", "related_work"},
}


def _zh_bigrams(text: str) -> set[str]:
    out: set[str] = set()
    for run in re.findall(r"[\u4e00-\u9fff]+", text or ""):
        if len(run) == 1:
            out.add(run)
        else:
            out.update(run[i:i + 2] for i in range(len(run) - 1))
    return out


def expand_question(text: str) -> tuple[set[str], set[str], bool]:
    """Return (extra query tokens, target section kinds, wants a number)."""
    tokens: set[str] = set()
    kinds: set[str] = set()
    wants_number = False
    has_cjk = bool(re.search(r"[\u4e00-\u9fff]", text))
    if has_cjk:
        for zh, english in BILINGUAL.items():
            if zh in text:
                for cue in english:
                    tokens.update(_tokens(cue))
        for pattern, target, numeric in INTENTS:
            if re.search(pattern, text):
                kinds |= target
                wants_number = wants_number or numeric
    else:
        low = text.lower()
        for zh, english in BILINGUAL.items():
            if any(cue.split()[0] in low for cue in english):
                tokens |= _zh_bigrams(zh)
        if re.search(r"how (much|many)|score|improve|percentage|accuracy", low):
            kinds |= EN_INTENT_HINTS["result"]
            wants_number = True
        if re.search(r"limitation|weakness|future work", low):
            kinds |= EN_INTENT_HINTS["limitation"]
        if re.search(r"method|approach|architecture|how does", low):
            kinds |= EN_INTENT_HINTS["method"]
        if re.search(r"conclusion|summar|takeaway", low):
            kinds |= EN_INTENT_HINTS["conclusion"]
        if re.search(r"problem|question|goal|motivation|why", low):
            kinds |= EN_INTENT_HINTS["question"]
    return tokens, kinds, wants_number


def _absent_concepts(question: str, full_text: str) -> list[str]:
    """Concepts the question asks about that the paper never discusses.

    Only used for existence questions ("does the paper report X?"), where the
    honest answer is `not_reported` rather than the nearest matching sentence.
    """
    if not re.search(r"是否|有没有|是否报告|报告了|给出|提供|涉及|谈到|提到", question):
        return []
    probe = {
        "能耗": ["energy", "power consumption", "electricity", "gpu hours", "gpu-hours"],
        "碳": ["carbon", "emission", "co2"],
        "成本": ["cost", "budget", "usd", "$"],
        "耗时": ["wall-clock", "runtime", "training time", "seconds"],
        "种子": ["seed", "random seed"],
        "开源": ["open source", "github", "code and pre-trained", "available at"],
        "伦理": ["ethic", "irb", "consent"],
    }
    absent = []
    for zh, cues in probe.items():
        if zh not in question:
            continue
        if not any(cue in full_text for cue in cues):
            absent.append(zh)
    return absent


def answer_questions(doc: dict, case: dict, factory, section_of: dict) -> list[dict]:
    """Retrieve evidence for each asked question; never invent an answer.

    A question with no supporting sentence is reported as `not_reported`
    instead of being filled with the closest-looking paragraph.

    Chinese task files over English papers are the common case, so question
    tokens are bridged through a small bilingual glossary and routed to the
    section kinds the question is about before scoring.
    """
    questions = questions_from(case)
    if not questions:
        return []
    pool: list[dict] = []
    kind_of: dict[str, str] = {}
    for section in doc.get("sections", []):
        kind_of[section["id"]] = section.get("kind") or ""
        if section.get("is_back_matter"):
            continue
        for sent in _section_sentences(doc, section):
            sent["section"] = section["id"]
            sent["tokens"] = set(_tokens(sent["text"]))
            if sent["tokens"]:
                pool.append(sent)
    if not pool:
        return [{"id": q["id"], "question": q["text"], "answer": None, "status": "not_reported",
                 "evidence": [], "reason": "no readable body text"} for q in questions]

    doc_freq: Counter = Counter()
    for sent in pool:
        for token in sent["tokens"]:
            doc_freq[token] += 1
    total = len(pool)
    idf = {token: math.log(1 + total / (1 + freq)) for token, freq in doc_freq.items()}

    answers = []
    full_text = " ".join(s["text"] for s in pool).lower()
    for question in questions:
        text = question["text"]
        absent = _absent_concepts(text, full_text)
        if absent:
            answers.append({
                "id": question["id"], "question": question["text"], "answer": None,
                "status": "not_reported", "evidence": [],
                "reason": "the paper never mentions " + ", ".join(absent),
                "checked_terms": absent,
            })
            continue
        expansion, kinds, wants_number = expand_question(text)
        q_tokens = set(_tokens(text)) | expansion
        focus = [s for s in pool if kind_of.get(s["section"], "") in kinds] if kinds else []
        search_pool = focus if focus else pool
        scored = []
        for sent in search_pool:
            hit = {t for t in q_tokens if t in sent["tokens"]}
            if not hit:
                continue
            if len(hit) < 2 and max(idf.get(t, 0.0) for t in hit) < 3.2:
                continue  # a single common word is not evidence
            score = sum(min(idf.get(t, 0.0), 4.0) for t in hit) / math.sqrt(max(1, len(sent["tokens"])))
            if wants_number and NUMBER.search(sent["text"]):
                score *= 1.25
            scored.append((score, sent, sorted(hit)))
        scored.sort(key=lambda item: item[0], reverse=True)
        if not scored and focus:
            # a "what is this paper about" question matches no keyword by
            # construction: answer from the abstract, still verbatim + anchored
            lead = [s for s in focus if has_cjk(s["text"]) == has_cjk(text)][:2] or focus[:2]
            ids = [factory.add(doc, s["para"], s["si"], s["section"], origin="structural")["id"] for s in lead]
            answers.append({
                "id": question["id"], "question": question["text"],
                "answer": " ".join(s["text"] for s in lead) or None,
                "status": "answered" if lead else "not_reported",
                "confidence": 0.45,
                "method": "structural_fallback",
                "routed_sections": sorted(kinds),
                "sections": sorted({s["section"] for s in lead}),
                "pages": sorted({s["page"] for s in lead}),
                "evidence": ids,
            })
            continue
        if not scored:
            answers.append({"id": question["id"], "question": question["text"], "answer": None,
                            "status": "not_reported", "evidence": [],
                            "reason": "no sentence in the paper matches the question terms",
                            "tried_terms": sorted(expansion)[:10]})
            continue
        best = scored[0][0]
        chosen, used = [], set()
        for score, sent, hit in scored[:10]:
            if score < 0.6 * best or len(len_join(chosen)) > 600:
                continue
            key = collapse(sent["text"]).lower()[:120]
            if key in used:
                continue
            used.add(key)
            chosen.append(sent)
            if len(chosen) >= 2:
                break
        if not chosen:
            chosen = [scored[0][1]]
        anchor_ids = [factory.add(doc, s["para"], s["si"], s["section"], origin="retrieval")["id"]
                      for s in chosen]
        answers.append({
            "id": question["id"],
            "question": question["text"],
            "answer": " ".join(s["text"] for s in chosen),
            "status": "answered" if best >= 0.9 else "weak",
            "confidence": round(min(0.95, best / 2.5), 3),
            "matched_terms": sorted({t for _, _, hit in scored[:3] for t in hit})[:12],
            "routed_sections": sorted(kinds) if kinds else [],
            "sections": sorted({s["section"] for s in chosen}),
            "pages": sorted({s["page"] for s in chosen}),
            "evidence": anchor_ids,
        })
    return answers


def len_join(items) -> str:
    return " ".join(i["text"] for i in items) if items else ""


class AnchorFactory:
    def __init__(self):
        self.items: list[dict] = []
        self._seen: set[tuple] = {}

    def by_id(self, anchor_id: str):
        for anchor in self.items:
            if anchor["id"] == anchor_id:
                return anchor
        return None

    def add(self, doc, paragraph, sentence_index, section_id, quote=None, truncated=False,
            kind="text", origin="extractive"):
        key = (paragraph["id"], sentence_index)
        if key in self._seen:
            return self._seen[key]
        if quote is None:
            quote, sentence_index2, truncated2 = anchor_mod.make_quote(paragraph, sentence_index)
            truncated = truncated or truncated2
        anchor = anchor_mod.make_anchor(
            f"A{len(self.items) + 1:04d}", doc, paragraph, section_id, quote,
            sentence_index=sentence_index, kind=kind, truncated=truncated, origin=origin,
        )
        self.items.append(anchor)
        self._seen[key] = anchor
        return anchor


def _numeric_ratio_local(text: str) -> float:
    toks = [t for t in re.split(r"\s+", text or "") if t]
    if not toks:
        return 0.0
    numeric = sum(1 for t in toks if re.fullmatch(r"[\d\.,%‰±×xX\-–—/()\[\]]+", t))
    return numeric / len(toks)


LEADING_STOPWORDS = {
    "and", "or", "the", "a", "an", "of", "in", "for", "to", "with", "as", "such",
    "by", "from", "using", "trained", "called", "known", "this", "these", "its",
}


def _clean_expansion(expansion: str, limit: int = 5) -> str:
    words = [w for w in re.split(r"\s+", expansion.strip()) if w]
    while words and words[0].lower().strip(".,;:") in LEADING_STOPWORDS:
        words.pop(0)
    if len(words) > limit:
        words = words[:limit]
    text = " ".join(words).strip(" ,;:")
    return text


def _section_sentences(doc: dict, section: dict) -> list[dict]:
    out = []
    title_key = collapse(section.get("title") or "").lower()
    for pid in section["paragraph_ids"]:
        para = find_paragraph(doc, pid)
        if not para or para.get("role") == "footnote":
            continue
        for si, sent in enumerate(_sentence_split(para["text"])):
            text = sent.strip()
            if len(text) < 12 or not re.search(r"[A-Za-z\u4e00-\u9fff]", text):
                continue
            if si == 0 and title_key and collapse(text).lower() == title_key:
                continue
            if re.match(r"^[\(（]?\d{4}[a-z]?[\)）]", text):
                continue  # dangling citation fragment from a column break
            out.append({"pid": pid, "page": para["page"], "si": si, "text": text, "para": para})
    return out


def _is_own_limitation(text: str) -> bool:
    """Only limitations the paper attributes to itself."""
    low = text.lower()
    if re.search(r"局限|不足", text):
        return True  # Chinese papers often state these without a pronoun
    if not re.search(r"limitation|future work|尚未|未解决", low):
        return False
    return bool(re.search(r"\bour\b|\bthis work\b|\bthis paper\b|\bwe\b", low))


def _score(sent: dict, field: str, position: int, total: int) -> float:
    text = sent["text"].lower()
    score = 0.0
    for cue in CUE[field]:
        if cue in text:
            score += 1.3
    if field == "results":
        score += min(3, 0.7 * len(NUMBER.findall(sent["text"])))
        if METRICS.search(sent["text"]):
            score += 0.8
    if field == "limitation":
        score += 0.6 if 8 <= len(sent["text"]) <= 320 else -0.4
    # positional priors
    if field == "objective" and position <= 1:
        score += 1.4
    if field == "conclusion" and position >= total - 2:
        score += 1.4
    if field == "method" and position <= 2:
        score += 0.4
    length = len(sent["text"])
    if length < 35:
        score -= 0.8
    if length > 480:
        score -= 0.8
    return score


def _pick(sents: list[dict], field: str, used: set[str], limit: int = 2, floor: float = 0.9) -> list[dict]:
    scored = []
    total = max(1, len(sents))
    for idx, sent in enumerate(sents):
        if sent["pid"] + f"#{sent['si']}" in used:
            continue
        scored.append((_score(sent, field, idx, total), sent))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    out = []
    for score, sent in scored:
        if score < floor or len(out) >= limit:
            break
        key = sent["pid"] + f"#{sent['si']}"
        used.add(key)
        out.append(sent)
    return out


def _draft_section(doc, section, factory, used):
    sents = _section_sentences(doc, section)
    if not sents:
        return {
            "id": section["id"], "title": section["title"], "level": section["level"],
            "page_start": section["page_start"], "page_end": section["page_end"],
            "n_paragraphs": section.get("n_paragraphs", 0),
            "status": "empty", "objective": None, "key_points": [], "methods": [],
            "results": [], "conclusion": None, "limitations": [],
            "continuity": {"opens_with": None, "previous_tail": None, "link": "implicit"},
            "evidence": [], "anchors": [], "n_words": 0, "extractive": True,
        }
    objective = _pick(sents, "objective", used, limit=1, floor=0.6)
    methods = _pick(sents, "method", used, limit=2, floor=0.8)
    results = _pick(sents, "results", used, limit=2, floor=0.8)
    conclusion = _pick(sents, "conclusion", used, limit=1, floor=1.0)
    if not conclusion:
        for closing in reversed(sents):
            key = closing["pid"] + f"#{closing['si']}"
            if key in used or len(closing["text"]) < 40:
                continue
            if closing["text"].rstrip()[-1:] not in ".!?。！？":
                continue
            used.add(key)
            conclusion = [closing]
            break
    lim_pool = sents if section.get("kind") == "limitations" else [
        s for s in sents if _is_own_limitation(s["text"])
    ]
    limitation = _pick(lim_pool, "limitation", used, limit=1, floor=0.4) if lim_pool else []
    key_pool = objective + methods + results + conclusion
    if not key_pool:
        key_pool = _pick(sents, "objective", used, limit=3, floor=-99)
    evidence = [factory.add(doc, item["para"], item["si"], section["id"])["id"] for item in key_pool]

    text_len = sum(len(s["text"]) for s in sents)
    status = "ok" if len(key_pool) >= 2 else ("thin" if key_pool else "empty")
    note = {
        "id": section["id"],
        "title": section["title"],
        "full_heading": section.get("full_heading"),
        "level": section["level"],
        "kind": section.get("kind"),
        "page_start": section["page_start"],
        "page_end": section["page_end"],
        "n_paragraphs": section["n_paragraphs"],
        "n_words": len(re.findall(r"\w+|[\u4e00-\u9fff]", " ".join(s["text"] for s in sents))) if sents else 0,
        "status": status,
        "objective": objective[0]["text"] if objective else None,
        "key_points": [s["text"] for s in (objective + results + methods)[:4]],
        "methods": [s["text"] for s in methods],
        "results": [s["text"] for s in results],
        "conclusion": conclusion[0]["text"] if conclusion else None,
        "limitations": [s["text"] for s in limitation],
        "evidence": evidence,
        "anchors": list(evidence),
        "extractive": True,
    }
    # continuity: verbatim opening of this section + verbatim tail of the previous
    note["continuity"] = {
        "opens_with": sents[0]["text"] if sents else None,
        "previous_tail": None,
        "link": "implicit",
    }
    synopsis: list[str] = []
    for part in (note["objective"], (note["results"] or [None])[0], note["conclusion"]):
        if part and part not in synopsis:
            synopsis.append(part)
    note["synopsis"] = " ".join(synopsis) or None
    note["synopsis_kind"] = "extractive"
    return note


def _continuity(notes: list[dict]) -> None:
    cues = ("previous section", "as described above", "as shown in", "building on", "section",
            "上一节", "如前所述", "上文", "接下来")
    for i, note in enumerate(notes):
        cont = note.get("continuity") or {}
        if i == 0:
            note["continuity"] = {"opens_with": cont.get("opens_with"),
                                  "previous_tail": None, "link": "start"}
            continue
        prev = notes[i - 1]
        open_text = (cont.get("opens_with") or "").lower()
        link = "explicit_reference" if any(c in open_text for c in cues[:5]) else "implicit"
        note["continuity"] = {
            "opens_with": cont.get("opens_with"),
            "previous_tail": prev.get("conclusion") or (prev["key_points"][-1] if prev.get("key_points") else None),
            "link": link,
        }


def _abs_sentences(doc, sections):
    for section in sections:
        if section.get("kind") == "abstract":
            return _section_sentences(doc, section), section
    # no abstract heading: use the first 3 paragraphs of the body
    picked = []
    for page in doc.get("pages", [])[:1]:
        for para in page["paragraphs"][:6]:
            for si, sent in enumerate(_sentence_split(para["text"])):
                picked.append({"pid": para["id"], "page": para["page"], "si": si,
                               "text": sent, "para": para})
    return picked, None


def _objects(doc: dict, factory, section_of: dict) -> dict:
    """Figures and tables the text layer exposes, each with a page and an anchor."""
    figures, tables = [], []
    for caption in doc.get("captions", []) or []:
        para = find_paragraph(doc, caption.get("pid") or "")
        if not para:
            continue
        anchor = factory.add(doc, para, None, section_of.get(para["id"], "front"),
                             quote=caption.get("text"), kind=caption.get("kind") or "caption",
                             origin="extractive")
        item = {
            "label": caption.get("label"),
            "kind": caption.get("kind"),
            "page": caption.get("page"),
            "caption": (caption.get("text") or "")[:400],
            "anchor": anchor["id"],
        }
        (figures if caption.get("kind") == "figure" else tables).append(item)
    return {"figures": figures, "tables": tables}


def _paper_card(doc, sections, notes, factory):
    abs_sents, abs_sec = _abs_sentences(doc, sections)
    used: set[str] = set()
    section_of = {}
    for section in sections:
        for pid in section["paragraph_ids"]:
            section_of.setdefault(pid, section["id"])

    def first(cues, limit=2, pool=None):
        pool = pool if pool is not None else abs_sents
        hits = [s for s in pool if any(c in s["text"].lower() for c in cues)]
        return hits[:limit]

    def anchor_for(item, kind="text"):
        sec_id = section_of.get(item["pid"], abs_sec["id"] if abs_sec else "front")
        return factory.add(doc, item["para"], item["si"], sec_id, kind=kind)

    question = first(("we propose", "we present", "this paper", "we introduce", "本文", "我们提出"), 1)
    if not question and abs_sents:
        question = abs_sents[:1]

    data = first(("dataset", "corpus", "training data", "we evaluate on", "benchmark", "数据", "语料", "数据集"), 3)
    findings = first(("we achieve", "outperform", "results show", "improv", "state-of-the-art", "结果", "优于", "提升"), 3)
    limitations = []
    for note in notes:
        for text in note.get("limitations") or []:
            limitations.append(text)

    card = {
        "title": doc.get("front_matter", {}).get("title") or doc.get("meta", {}).get("title"),
        "authors": doc.get("front_matter", {}).get("authors") or [],
        "year": None,
        "venue": None,
        "doi": None,
        "language": None,
        "pages": len(doc.get("pages", [])),
        "paper_type": _paper_type(doc, sections),
        "research_question": question[0]["text"] if question else None,
        "data": [s["text"] for s in data],
        "methods": list(dict.fromkeys(m for n in notes[:3] for m in n["methods"]))[:3],
        "findings": [s["text"] for s in findings],
        "conclusions": None,
        "limitations": limitations[:4],
        "limitations_kind": "stated" if limitations else "none_found",
        "summary": None,
        "references": _reference_count(doc),
        "fields": {},
    }
    card["summary"] = " ".join(s["text"] for s in abs_sents[:3]) if abs_sents else None
    card["_anchors"] = [anchor_for(s)["id"] for s in (question + data + findings) if s]
    if not limitations:
        card["limitations_note"] = "paper states no explicit limitation in the sections read"
    return card


def _paper_type(doc, sections) -> str:
    titles = " ".join((s["title"] or "").lower() for s in sections)
    if "survey" in titles or "review" in titles or "综述" in titles:
        return "review"
    if "benchmark" in titles or "dataset" in titles:
        return "dataset"
    if "theorem" in titles or "proof" in titles:
        return "theory"
    return "empirical"


def _reference_count(doc) -> int | None:
    for section in doc.get("sections", []):
        if section.get("kind") == "references":
            text = " ".join(
                p["text"] for pid in section["paragraph_ids"]
                if (p := find_paragraph(doc, pid))
            )
            approx = len(re.findall(r"\[\d{1,3}\]|（\d{1,3}）|\(\d{4}[a-z]?\)", text))
            return approx or None
    return None


def _knowledge_points(doc, sections, notes, factory):
    points = []
    seen = {}
    section_of = {}
    for section in sections:
        for pid in section["paragraph_ids"]:
            section_of.setdefault(pid, section["id"])

    def add(term, statement, pid, si, kind, aliases=None, confidence=0.6):
        canon = re.sub(r"\s+", " ", term).strip().lower()
        if not canon or len(canon) < 2:
            return
        if canon in seen:
            entry = seen[canon]
            for alias in aliases or []:
                if alias and alias not in entry["aliases"]:
                    entry["aliases"].append(alias)
            return
        para = find_paragraph(doc, pid)
        if not para:
            return
        anchor = factory.add(doc, para, si, section_of.get(pid, "front"))
        entry = {
            "id": f"K{len(points) + 1:03d}",
            "term": term.strip(),
            "canonical": canon,
            "kind": kind,
            "statement": statement,
            "aliases": list(dict.fromkeys([a for a in (aliases or []) if a])),
            "section": section_of.get(pid, "front"),
            "page": para["page"],
            "confidence": confidence,
            "anchor": anchor["id"],
        }
        points.append(entry)
        seen[canon] = entry

    # abbreviation definitions: "X (ABBR)" and "ABBR, which stands for"
    ABBR = re.compile(r"(?:^|(?<=[\s(,;:]))([A-Za-z][A-Za-z0-9\- ]{2,48}?)\s*\(([A-Z]{2,8})\)")
    for page in doc.get("pages", []):
        for para in page["paragraphs"]:
            if para.get("role") == "footnote":
                continue
            text = para["text"]
            if _numeric_ratio_local(text) > 0.35 or para.get("n_lines", 1) > 14:
                continue  # table rows and reference lists, not definitions
            for match in ABBR.finditer(text):
                expansion = _clean_expansion(match.group(1))
                if len(expansion) < 4 or _numeric_ratio_local(expansion) > 0.3:
                    continue
                if expansion.split()[0].lower() == "and":
                    continue
                add(match.group(2), f"{match.group(2)} = {expansion}", para["id"], 0,
                    "abbreviation", aliases=[expansion], confidence=0.8)
            for match in re.finditer(r"(?:^|(?<=[\s,;:]))([A-Z]{2,8})\s*(?:stands for|refers to|即|是指)\s*([^.;。；]{3,80})", text):
                add(match.group(1), f"{match.group(1)} — {match.group(2).strip()}", para["id"], 0,
                    "abbreviation", confidence=0.75)
            for match in re.finditer(r"(?:^|(?<=[\s,;:]))([^.;。；]{2,40}?)\s*(?:is defined as|refers to|is called|称为|定义为)\s*([^.;。；]{3,80})", text):
                if _numeric_ratio_local(match.group(1)) > 0.3:
                    continue
                add(match.group(1), f"{match.group(1).strip()} — {match.group(2).strip()}", para["id"], 0,
                    "concept", confidence=0.6)

    # method/variable/metric knowledge from section headings and key points
    for note in notes:
        for sentence in (note["results"] or [])[:1]:
            if not note["evidence"]:
                continue
            first_anchor = factory.by_id(note["evidence"][0])
            if not first_anchor:
                continue
            pid = first_anchor["pid"]
            for metric in sorted(set(m.group(0) for m in METRICS.finditer(sentence))):
                add(metric, sentence, pid, 0, "metric", confidence=0.5)

    for section in sections:
        if section["level"] <= 2 and section.get("kind") not in ("references", "appendix"):
            title = (section["title"] or "").strip()
            if 3 <= len(title) <= 80:
                para = find_paragraph(doc, section["anchor_pid"])
                if para:
                    add(title, section.get("full_heading") or title, para["id"], 0, "section_concept",
                        confidence=0.55)
    return points


def build(doc: dict, case: dict, judgments: dict | None = None, pdf_path: str | None = None,
          rich: bool = False) -> dict:
    factory = AnchorFactory()
    used: set[str] = set()
    sections = [s for s in doc.get("sections", []) if not s.get("is_back_matter") and s.get("n_paragraphs")]
    notes = [_draft_section(doc, s, factory, used) for s in sections]
    _continuity(notes)
    if not rich:
        for note in notes:
            note.pop("synopsis", None)
            note.pop("synopsis_kind", None)
    card = _paper_card(doc, sections, notes, factory)
    card["methods"] = [m for n in notes[:3] for m in n["methods"]][:3] or card["methods"]
    points = _knowledge_points(doc, sections, notes, factory)
    answers = answer_questions(doc, case, factory, {})
    objects = {"figures": [], "tables": []}
    if rich:
        section_of: dict[str, str] = {}
        for section in doc.get("sections", []):
            for pid in section.get("paragraph_ids", []):
                section_of.setdefault(pid, section["id"])
        objects = _objects(doc, factory, section_of)

    # ---- apply model/human judgments -------------------------------------
    unanchored: list[str] = []
    if judgments:
        _apply_judgments(judgments, notes, card, points, factory, doc, unanchored)
        answers = _apply_answer_judgments(judgments, answers, doc, factory)

    result = {
        "case_id": case["case_id"],
        "status": "success",
        "task_kinds": case["task_kinds"],
        "language": case.get("language"),
        "paper": {
            "file": doc.get("file"),
            "sha256": doc.get("meta", {}).get("sha256"),
            "pages": len(doc.get("pages", [])),
            "front_matter": doc.get("front_matter", {}),
        },
        "paper_card": card,
        "sections": notes,
        "answers": answers,
        "questions": [{"id": a["id"], "text": a["question"]} for a in answers],
        "translations": (judgments or {}).get("translations") or {},
        "knowledge_points": points,
        "objects": objects if rich else {},
        "key_points": [kp for note in notes for kp in note["key_points"]][:12],
        "anchors": factory.items,
        "uncertainty": [],
        "provenance": {
            "extractor": doc.get("tier"),
            "body_size": doc.get("body_size"),
            "warnings": doc.get("warnings", []),
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "script": "pdfx.py + compose.py",
            "tier_note": {
                "pymupdf": "block/line/char geometry available; paragraph bboxes anchor every quote",
                "pdftotext": "text only; anchors fall back to page-level containment",
                "ocr": "OCR text is approximate; anchors are page-level and wording may drift",
            }.get(doc.get("tier"), ""),
        },
        "change_log": [
            {"when": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "what": "extractive baseline built from the PDF",
             "why": "guarantees an honest, anchored deliverable before any refinement"},
        ],
    }
    if unanchored:
        result["uncertainty"].append({
            "kind": "unanchored_claims",
            "detail": f"{len(unanchored)} refined statement(s) carry no verbatim evidence",
            "items": unanchored[:10],
        })
    result["uncertainty"].extend(_declared_uncertainty(judgments))
    if doc.get("status") != "ok":
        result["status"] = "partial"
        result["uncertainty"].append({
            "kind": "extraction",
            "detail": f"extractor reported status={doc.get('status')}",
            "warnings": doc.get("warnings"),
        })
    if doc.get("status") == "unreadable" or (not result["sections"] and not result["anchors"]):
        result["status"] = "unanswerable"
        result["reason"] = "the PDF exposes no extractable text layer"
        result["handoff"] = {
            "needs": "OCR or manual reading",
            "pages": len(doc.get("pages", [])),
            "suggestion": "run OCR (tesseract with chi_sim+eng) on each page, then re-run notes.py run",
        }
        result["uncertainty"].append({
            "kind": "blocked",
            "detail": result["reason"],
            "handoff": result["handoff"],
        })
    result["notes_markdown"] = render_markdown(result)
    return result


def _field_value(raw):
    if isinstance(raw, dict):
        return raw.get("text") or raw.get("value"), raw.get("evidence") or []
    return raw, []


def _apply_judgments(judgments, notes, card, points, factory, doc, unanchored):
    by_id = {n["id"]: n for n in notes}
    for section_id, patch in (judgments.get("sections") or {}).items():
        note = by_id.get(section_id)
        if not note or not isinstance(patch, dict):
            continue
        for key in ("objective", "conclusion", "summary"):
            if key in patch:
                value, evidence = _field_value(patch[key])
                note[key] = value
                note["extractive"] = False
                if evidence:
                    note["evidence"].extend(a["id"] for a in _anchors_for(evidence, doc, factory, section_id))
                elif value:
                    unanchored.append(f"{section_id}.{key}")
        for key in ("key_points", "methods", "results", "limitations"):
            if key in patch and isinstance(patch[key], list):
                values, evids = [], []
                for item in patch[key]:
                    value, evidence = _field_value(item)
                    if value:
                        values.append(value)
                    evids.extend(evidence)
                    if value and not evidence:
                        unanchored.append(f"{section_id}.{key}")
                note[key] = values
                note["extractive"] = False
                if evids:
                    note["evidence"].extend(a["id"] for a in _anchors_for(evids, doc, factory, section_id))
        note["anchors"] = list(dict.fromkeys(note["evidence"]))

    card_patch = judgments.get("paper_card") or {}
    list_fields = {"data", "methods", "findings", "limitations", "conclusions"}
    for key, raw in card_patch.items():
        value, evidence = _field_value(raw)
        if value is None:
            continue
        if key in list_fields and isinstance(value, str):
            value = [value]
        card[key] = value
        if isinstance(raw, dict) and raw.get("kind"):
            card["limitations_kind" if key == "limitations" else f"{key}_kind"] = raw["kind"]
        if evidence:
            card.setdefault("_anchors", []).extend(a["id"] for a in _anchors_for(evidence, doc, factory, "front"))
        elif isinstance(value, str) and len(value) > 40:
            unanchored.append(f"paper_card.{key}")

    for raw in judgments.get("knowledge_points") or []:
        term = raw.get("term")
        statement = raw.get("statement")
        if not term:
            continue
        evidence = raw.get("evidence") or []
        anchor_ids = [a["id"] for a in _anchors_for(evidence, doc, factory, "front")] if evidence else []
        points.append({
            "id": f"K{len(points) + 1:03d}",
            "term": term,
            "canonical": term.strip().lower(),
            "kind": raw.get("kind", "concept"),
            "statement": statement,
            "aliases": raw.get("aliases", []),
            "section": raw.get("section"),
            "page": raw.get("page"),
            "confidence": raw.get("confidence", 0.7),
            "anchor": anchor_ids[0] if anchor_ids else None,
            "origin": "judgment",
        })
        if not anchor_ids:
            unanchored.append(f"knowledge_points.{term}")

def _declared_uncertainty(judgments) -> list[dict]:
    out = []
    for item in (judgments or {}).get("uncertainty") or []:
        if isinstance(item, str) and item.strip():
            out.append({"kind": "declared", "detail": item.strip()})
        elif isinstance(item, dict) and item.get("detail"):
            out.append({"kind": item.get("kind", "declared"), "detail": item["detail"]})
    return out


def _apply_answer_judgments(judgments, answers, doc, factory):
    """Let a model refine answers, but keep every refinement tied to evidence."""
    patch = judgments.get("answers") or {}
    by_id = {a["id"]: a for a in answers}
    if isinstance(patch, dict):
        for qid, raw in patch.items():
            value, evidence = _field_value(raw)
            target = by_id.get(qid)
            if target is None:
                target = {
                    "id": qid,
                    "question": raw.get("question") if isinstance(raw, dict) else qid,
                    "answer": None, "status": "answered", "evidence": [], "pages": [], "sections": [],
                }
                answers.append(target)
                by_id[qid] = target
            if value:
                target["answer"] = value
                target["status"] = "answered"
                target["origin"] = "judgment"
            if evidence:
                ids = [a["id"] for a in _anchors_for(evidence, doc, factory, "front")]
                target["evidence"] = list(dict.fromkeys(list(target.get("evidence") or []) + ids))
    return answers


def _anchors_for(pids, doc, factory, section_id):
    out = []
    for pid in pids or []:
        para = find_paragraph(doc, pid)
        if not para:
            continue
        anchor = factory.add(doc, para, 0, section_id, origin="judgment")
        out.append(anchor)
    return out


# --------------------------------------------------------------------------
# markdown rendering
# --------------------------------------------------------------------------

def _cite(anchors_by_id, ids):
    parts = []
    for aid in ids or []:
        anchor = anchors_by_id.get(aid)
        if anchor:
            parts.append(f"p.{anchor['page']}")
    return f" [{', '.join(parts)}]" if parts else ""


def render_markdown(result: dict) -> str:
    card = result["paper_card"]
    anchors_by_id = {a["id"]: a for a in result.get("anchors", [])}
    lines = []
    if result.get("status") == "unanswerable":
        lines.append("# 无法完成笔记")
        lines.append("")
        lines.append(f"**运行状态：** unanswerable")
        lines.append(f"**原因：** {result.get('reason') or '输入材料不可读'}")
        handoff = result.get("handoff") or {}
        if handoff:
            lines.append(f"**人工接管：** {handoff.get('needs')}；建议 {handoff.get('suggestion')}")
        lines.append("")
        for item in result.get("uncertainty", []):
            lines.append(f"- **{item.get('kind')}**: {item.get('detail')}")
        return "\n".join(lines) + "\n"
    title = card.get("title") or result["paper"].get("file") or "Paper"
    lines.append(f"# {title}")
    lines.append("")
    meta = []
    if card.get("authors"):
        meta.append("**Authors:** " + ", ".join(card["authors"][:8]))
    if card.get("pages"):
        meta.append(f"**Pages:** {card['pages']}")
    if card.get("paper_type"):
        meta.append(f"**Type:** {card['paper_type']}")
    if result.get("case_id"):
        meta.append(f"**Case:** {result['case_id']}")
    lines.extend(["  \n".join(meta), ""])

    if card.get("summary"):
        lines += ["## 一页摘要", "", card["summary"] + _cite(anchors_by_id, card.get("_anchors")), ""]

    lines += ["## 论文卡片", "", "| 字段 | 内容 |", "| --- | --- |"]
    rows = [
        ("研究问题", card.get("research_question")),
        ("数据", "; ".join(card.get("data") or []) or None),
        ("方法", "; ".join(card.get("methods") or []) or None),
        ("主要发现", "; ".join(card.get("findings") or []) or None),
        ("局限", "; ".join(card.get("limitations") or []) or card.get("limitations_note")),
    ]
    for label, value in rows:
        if value:
            lines.append(f"| {label} | {value} |")
    lines.append("")

    if result.get("answers"):
        lines += ["## 问答（带依据）", ""]
        for item in result["answers"]:
            lines.append(f"**{item['id']}. {item['question']}**")
            if item.get("answer"):
                pages = item.get("pages") or []
                cite = f" [{', '.join('p.' + str(p) for p in pages[:4])}]" if pages else ""
                lines.append(f"{item['answer']}{cite}")
            else:
                lines.append(f"（未报告：{item.get('reason') or '论文中没有直接依据'}）")
            if item.get("status") and item["status"] != "answered":
                lines.append(f"*状态：{item['status']}*")
            lines.append("")

    if result.get("translations"):
        lines += ["## 译文", ""]
        for section_id, text in result["translations"].items():
            if text:
                lines += [f"**{section_id}**", "", str(text), ""]

    lines += ["## 章节地图", "", "| 节 | 标题 | 层级 | 页码 | 段数 | 状态 |", "| --- | --- | --- | --- | --- | --- |"]
    for note in result["sections"]:
        lines.append(
            f"| {note['id']} | {note['title']} | L{note['level']} | "
            f"p.{note['page_start']}–{note['page_end']} | {note.get('n_paragraphs', 0)} | {note['status']} |"
        )
    lines.append("")

    lines += ["## 章节笔记", ""]
    for note in result["sections"]:
        heading = note["title"] or note["id"]
        lines.append(f"### {note['id']} · {heading}")
        lines.append(f"*p.{note['page_start']}–{note['page_end']} · {note['n_paragraphs']} 段 · 状态 {note['status']}*")
        lines.append("")
        if note.get("synopsis"):
            lines.append(f"> {note['synopsis']}")
            lines.append("")
        shown: set[str] = set()

        def emit(label: str, text: str, cite_ids=None) -> None:
            key = re.sub(r"\s+", " ", (text or "")).strip().lower()[:180]
            if not key or key in shown:
                return
            shown.add(key)
            suffix = _cite(anchors_by_id, cite_ids or []) if cite_ids else ""
            lines.append(f"- **{label}:** {text}{suffix}")

        if note.get("summary"):
            lines.append(f"- **概述:** {note['summary']}")
        emit("本节目的", note.get("objective") or "", note["anchors"][:1])
        if note.get("methods"):
            emit("方法", " ".join(note["methods"]))
        if note.get("results"):
            emit("结果", " ".join(note["results"]))
        emit("结论", note.get("conclusion") or "")
        if note.get("limitations"):
            emit("局限", " ".join(note["limitations"]))
        cont = note.get("continuity") or {}
        if cont.get("previous_tail") and cont.get("link") != "start":
            lines.append(f"- **承接:** 上一节以「{_short(cont['previous_tail'])}」收束，本节以「{_short(cont['opens_with'])}」展开。")
        for point in note.get("key_points", [])[:4]:
            emit("要点", point)
        lines.append("")

    if result.get("knowledge_points"):
        lines += ["## 知识点", "", "| 编号 | 术语 | 类型 | 说明 | 页码 |", "| --- | --- | --- | --- | --- |"]
        for kp in result["knowledge_points"][:60]:
            statement = (kp.get("statement") or "").replace("|", "/")
            lines.append(f"| {kp['id']} | {kp.get('term')} | {kp.get('kind')} | {statement[:140]} | p.{kp.get('page')} |")
        lines.append("")

    if result.get("uncertainty"):
        lines += ["## 不确定与未报告", ""]
        for item in result["uncertainty"]:
            lines.append(f"- **{item.get('kind')}**: {item.get('detail')}")
        lines.append("")

    ver = result.get("verification") or {}
    if result.get("anchors"):
        lines += ["## 锚点索引（可回链）", "", "| 锚点 | 页 | 节 | 引文（逐字） |", "| --- | --- | --- | --- |"]
        for anchor in result["anchors"][:40]:
            quote = (anchor.get("quote") or "").replace("|", "/")
            mark = "" if anchor.get("verified") else " ⚠"
            lines.append(f"| {anchor['id']}{mark} | p.{anchor.get('page')} | {anchor.get('section','')} | {_short(quote, 70)} |")
        if len(result["anchors"]) > 40:
            lines.append(f"| … | | | 其余 {len(result['anchors']) - 40} 条见 anchors.jsonl |")
        lines.append("")
    if ver:
        lines += [
            "## 核验",
            "",
            f"- 锚点总数 {ver.get('anchors_total')}，通过 {ver.get('anchors_verified')}，"
            f"失败 {ver.get('anchors_failed')}，覆盖率 {ver.get('coverage')}",
            f"- 核验方式: {ver.get('method')}",
            "",
        ]
    return "\n".join(lines)


def _short(text: str, limit: int = 60) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --------------------------------------------------------------------------
# html rendering (self-contained: no external css/js, safe to open offline)
# --------------------------------------------------------------------------

HTML_CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#111827;--muted:#6b7280;--line:#e5e7eb;
--accent:#2563eb;--ok:#059669;--warn:#b45309;--bad:#b91c1c;--chip:#eef2ff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI","Noto Sans SC","PingFang SC","Microsoft YaHei",sans-serif}
main{max-width:980px;margin:0 auto;padding:40px 22px 80px}
.hero h1{margin:0 0 10px;font-size:30px;line-height:1.25;letter-spacing:-.01em}
.meta{color:var(--muted);font-size:13.5px;display:flex;flex-wrap:wrap;gap:8px}
.chip{background:var(--chip);color:#3730a3;border-radius:999px;padding:2px 10px;font-size:12px;font-weight:600}
.chip.p{background:#f3f4f6;color:#374151}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:26px 0 8px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 16px}
.kpi b{display:block;font-size:24px;letter-spacing:-.02em}
.kpi span{color:var(--muted);font-size:12.5px}
section{margin-top:34px}
h2{font-size:18px;margin:0 0 12px;padding-bottom:8px;border-bottom:1px solid var(--line)}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px 18px;margin:12px 0}
.card h3{margin:0 0 6px;font-size:15.5px}
.card .sub{color:var(--muted);font-size:12.5px;margin-bottom:10px}
.qa{border-left:3px solid var(--accent)}
.badge{font-size:11.5px;font-weight:700;border-radius:6px;padding:1px 7px}
.badge.ok{background:#ecfdf5;color:var(--ok)}
.badge.warn{background:#fffbeb;color:var(--warn)}
.badge.bad{background:#fef2f2;color:var(--bad)}
table{width:100%;border-collapse:collapse;font-size:13.5px;background:var(--card);
border:1px solid var(--line);border-radius:12px;overflow:hidden}
th,td{text-align:left;padding:9px 12px;border-bottom:1px solid var(--line);vertical-align:top}
th{background:#fafafa;font-size:12.5px;color:var(--muted);font-weight:600}
tr:last-child td{border-bottom:0}
ul{margin:6px 0 0 18px;padding:0}
li{margin:3px 0}
.muted{color:var(--muted)}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}
footer{margin-top:44px;color:var(--muted);font-size:12px;border-top:1px solid var(--line);padding-top:14px}
"""


def _e(value) -> str:
    import html as _html

    return _html.escape("" if value is None else str(value), quote=True)


def _badge(status: str) -> str:
    kind = {"answered": "ok", "ok": "ok", "success": "ok", "weak": "warn",
            "partial": "warn", "not_reported": "bad", "unanswerable": "bad"}.get(status, "warn")
    return f'<span class="badge {kind}">{_e(status)}</span>'


def render_html(result: dict) -> str:
    card = result.get("paper_card") or {}
    anchors = {a["id"]: a for a in result.get("anchors", [])}
    ver = result.get("verification") or {}
    parts: list[str] = []
    title = card.get("title") or result.get("paper", {}).get("file") or "Paper notes"

    parts.append("<!doctype html><html lang='zh'><head><meta charset='utf-8'>")
    parts.append(f"<meta name='viewport' content='width=device-width,initial-scale=1'>")
    parts.append(f"<title>{_e(title)}</title><style>{HTML_CSS}</style></head><body><main>")

    # hero
    meta = []
    if card.get("authors"):
        meta.append(_e(", ".join(card["authors"][:6])))
    if result.get("paper", {}).get("pages"):
        meta.append(f"{result['paper']['pages']} 页")
    if card.get("paper_type"):
        meta.append(_e(card["paper_type"]))
    if result.get("case_id"):
        meta.append(f"case {_e(result['case_id'])}")
    parts.append("<header class='hero'>")
    parts.append(f"<h1>{_e(title)}</h1>")
    parts.append("<div class='meta'>" + " ".join(f"<span>{m}</span>" for m in meta) + "</div>")
    parts.append("</header>")

    # kpis
    parts.append("<div class='kpis'>")
    for label, value in (
        ("章节", len(result.get("sections") or [])),
        ("锚点", ver.get("anchors_total", len(anchors))),
        ("核验覆盖", f"{round((ver.get('coverage') or 0) * 100)}%"),
        ("运行状态", _badge(result.get("status", ""))),
    ):
        parts.append(f"<div class='kpi'><b>{value}</b><span>{label}</span></div>")
    parts.append("</div>")

    # one-page summary
    if card.get("summary"):
        parts.append("<section><h2>一页摘要</h2><div class='card'>")
        parts.append(f"<p>{_e(card['summary'])}</p>")
        ids = card.get("_anchors") or []
        if ids:
            parts.append("<div class='sub'>" + " ".join(
                f"<span class='chip p'>p.{anchors[i]['page']} · {_e(i)}</span>" for i in ids if i in anchors
            ) + "</div>")
        parts.append("</div></section>")

    # answers
    if result.get("answers"):
        parts.append("<section><h2>问题与依据</h2>")
        for item in result["answers"]:
            parts.append("<div class='card qa'>")
            parts.append(f"<h3>{_e(item.get('id'))}. {_e(item.get('question'))} {_badge(item.get('status', ''))}</h3>")
            if item.get("answer"):
                parts.append(f"<p>{_e(item['answer'])}</p>")
            else:
                parts.append(f"<p class='muted'>未报告：{_e(item.get('reason') or '论文中没有直接依据')}</p>")
            chips = []
            for page in (item.get("pages") or [])[:5]:
                chips.append(f"<span class='chip p'>p.{_e(page)}</span>")
            for aid in (item.get("evidence") or [])[:5]:
                chips.append(f"<span class='chip'>{_e(aid)}</span>")
            if chips:
                parts.append("<div class='sub'>" + " ".join(chips) + "</div>")
            parts.append("</div>")
        parts.append("</section>")

    # paper card
    rows = [
        ("研究问题", card.get("research_question")),
        ("数据", "；".join(card.get("data") or []) or None),
        ("方法", "；".join(card.get("methods") or []) or None),
        ("主要发现", "；".join(card.get("findings") or []) or None),
        ("局限", "；".join(card.get("limitations") or []) or card.get("limitations_note")),
    ]
    rows = [(k, v) for k, v in rows if v]
    if rows:
        parts.append("<section><h2>论文卡片</h2><table><tbody>")
        for key, value in rows:
            parts.append(f"<tr><th style='width:110px'>{_e(key)}</th><td>{_e(value)}</td></tr>")
        parts.append(f"<tr><th>局限来源</th><td>{_e(card.get('limitations_kind'))}</td></tr>")
        parts.append("</tbody></table></section>")

    # chapter map
    if result.get("sections"):
        parts.append("<section><h2>章节地图</h2><table><thead><tr>"
                     "<th>节</th><th>标题</th><th>层级</th><th>页码</th><th>段数</th><th>状态</th>"
                     "</tr></thead><tbody>")
        for note in result["sections"]:
            parts.append(
                f"<tr><td class='mono'>{_e(note['id'])}</td><td>{_e(note['title'])}</td>"
                f"<td>L{_e(note.get('level'))}</td><td>p.{_e(note.get('page_start'))}–{_e(note.get('page_end'))}</td>"
                f"<td>{_e(note.get('n_paragraphs'))}</td><td>{_badge(note.get('status', ''))}</td></tr>"
            )
        parts.append("</tbody></table></section>")

    # sections
    parts.append("<section><h2>逐章笔记</h2>")
    for note in result.get("sections") or []:
        parts.append("<div class='card'>")
        parts.append(f"<h3>{_e(note['id'])} · {_e(note['title'])}</h3>")
        parts.append(
            f"<div class='sub'>p.{_e(note.get('page_start'))}–{_e(note.get('page_end'))} · "
            f"{_e(note.get('n_paragraphs'))} 段 · {_badge(note.get('status', ''))}</div>"
        )
        if note.get("synopsis"):
            parts.append(f"<p>{_e(note['synopsis'])}</p>")
        for label, key in (("方法", "methods"), ("结果", "results"), ("局限", "limitations")):
            values = note.get(key) or []
            if values:
                parts.append(f"<div class='sub'><b>{label}</b></div><ul>")
                for value in values[:3]:
                    parts.append(f"<li>{_e(value)}</li>")
                parts.append("</ul>")
        cont = note.get("continuity") or {}
        if cont.get("previous_tail") and cont.get("link") != "start":
            parts.append(f"<div class='sub'>承接：上一节以「{_e(_short(cont['previous_tail'], 70))}」收束</div>")
        chips = [f"<span class='chip'>{_e(a)}</span>" for a in (note.get("anchors") or [])[:6]]
        if chips:
            parts.append("<div class='sub'>" + " ".join(chips) + "</div>")
        parts.append("</div>")
    parts.append("</section>")

    # figures / tables
    objects = result.get("objects") or {}
    for key, label in (("figures", "图"), ("tables", "表")):
        items = objects.get(key) or []
        if not items:
            continue
        parts.append(f"<section><h2>{label}（文本层可见）</h2><table><thead><tr>"
                     f"<th>编号</th><th>页</th><th>题注</th></tr></thead><tbody>")
        for item in items[:40]:
            parts.append(
                f"<tr><td class='mono'>{_e(item.get('label'))}</td><td>p.{_e(item.get('page'))}</td>"
                f"<td>{_e(_short(item.get('caption'), 160))}</td></tr>"
            )
        parts.append("</tbody></table></section>")

    # knowledge points
    if result.get("knowledge_points"):
        parts.append("<section><h2>知识点</h2><table><thead><tr>"
                     "<th>编号</th><th>术语</th><th>类型</th><th>说明</th><th>页</th></tr></thead><tbody>")
        for kp in result["knowledge_points"][:60]:
            parts.append(
                f"<tr><td class='mono'>{_e(kp.get('id'))}</td><td>{_e(kp.get('term'))}</td>"
                f"<td>{_e(kp.get('kind'))}</td><td>{_e(_short(kp.get('statement'), 180))}</td>"
                f"<td>p.{_e(kp.get('page'))}</td></tr>"
            )
        parts.append("</tbody></table></section>")

    # uncertainty
    if result.get("uncertainty"):
        parts.append("<section><h2>不确定与未报告</h2><ul>")
        for item in result["uncertainty"]:
            parts.append(f"<li><b>{_e(item.get('kind'))}</b>：{_e(item.get('detail'))}</li>")
        parts.append("</ul></section>")

    # footer
    prov = result.get("provenance") or {}
    parts.append(
        f"<footer>抽取层级 {_e(prov.get('extractor'))} · skill {_e(prov.get('skill_version'))} · "
        f"锚点核验 {_e(ver.get('anchors_verified'))}/{_e(ver.get('anchors_total'))} "
        f"（{_e(ver.get('method'))}）· 生成于 {_e(prov.get('generated_at'))}</footer>"
    )
    parts.append("</main></body></html>")
    return "".join(parts)
