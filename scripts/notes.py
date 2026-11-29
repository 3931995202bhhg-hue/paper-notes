#!/usr/bin/env python3
"""notes -- the entry point of the 閺傚洨灏為幀鑽ょ波娑撳海绮ㄩ弸鍕缁楁棁顔?skill.

    python scripts/notes.py run --case-dir /input --out /app/output
    python scripts/notes.py run --case-dir /input --out /app/output --judgments judgments.json
    python scripts/notes.py extract --pdf paper.pdf --out extract.json
    python scripts/notes.py verify --out /app/output

`run` never depends on the model: it produces a complete, anchored baseline.
`judgments.json` (see references/judgment-schema.md) refines the wording while
keeping every refinement tied to evidence or explicitly marked unanchored.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
import time
import traceback

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import anchors as anchor_mod  # noqa: E402
import compose  # noqa: E402
import contract as contract_mod  # noqa: E402
import pdfx  # noqa: E402

SKILL_VERSION = "1.0.0"


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_json(path: str, payload) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def _write_anchors_jsonl(path: str, anchors: list[dict]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        for anchor in anchors:
            fh.write(json.dumps(anchor, ensure_ascii=False) + "\n")


def _write_kp_csv(path: str, points: list[dict]) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["id", "term", "kind", "statement", "section", "page", "confidence", "anchor"])
        for kp in points:
            writer.writerow([
                kp.get("id"), kp.get("term"), kp.get("kind"), kp.get("statement"),
                kp.get("section"), kp.get("page"), kp.get("confidence"), kp.get("anchor"),
            ])


def _write_views(result: dict, out_dir: str, rich: bool = False) -> None:
    with open(os.path.join(out_dir, "notes.md"), "w", encoding="utf-8") as fh:
        fh.write(result.get("notes_markdown") or "")
    if not rich:
        return
    try:
        html = compose.render_html(result)
    except Exception:  # never let presentation break the deliverable
        html = "<!doctype html><meta charset='utf-8'><pre>HTML rendering failed; see notes.md</pre>"
    with open(os.path.join(out_dir, "notes.html"), "w", encoding="utf-8") as fh:
        fh.write(html)


def brief(case_dir: str, per_section: int = 3, max_sections: int = 60) -> str:
    """Compact evidence pack for one model pass: cheap to read, enough to refine."""
    case = contract_mod.load(case_dir)
    if not case["papers"]:
        return "no PDF found in the case directory"
    doc = pdfx.extract(case["papers"][0]["path"])
    out: list[str] = []
    fm = doc.get("front_matter") or {}
    out.append(f"paper: {fm.get('title') or doc.get('file')} | pages {len(doc.get('pages', []))} | tier {doc.get('tier')}")
    out.append(f"case: {case['case_id']} | task: {','.join(case['task_kinds'])}")
    sections = [s for s in doc.get("sections", []) if not s.get("is_back_matter") and s.get("n_paragraphs")]
    out.append(f"sections: {len(sections)}")
    for section in sections[:max_sections]:
        out.append(f"\n## {section['id']} {section['title']} (p.{section['page_start']}-{section['page_end']}, "
                   f"{section['n_paragraphs']} paras, kind={section.get('kind')})")
        picked = 0
        for sent in compose._section_sentences(doc, section):
            if len(sent["text"]) < 25:
                continue
            out.append(f"- [{sent['pid']} p.{sent['page']}] {sent['text'][:320]}")
            picked += 1
            if picked >= per_section:
                break
    questions = compose.questions_from(case)
    if questions:
        out.append(f"\nquestions: {len(questions)}")
        for question in questions:
            out.append(f"- {question['id']}: {question['text']}")
    out.append("\n写 judgments.json 时用上面的 [pid] 作为 evidence；"
               "没有证据的句子会被标成 unanchored。")
    return "\n".join(out)


def run(case_dir: str, out_dir: str, judgments_path: str | None = None,
        max_pages: int | None = None, do_verify: bool = True, rich: bool = False) -> dict:
    t0 = time.time()
    os.makedirs(out_dir, exist_ok=True)
    log: list[str] = []

    def say(msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        log.append(line)
        print(line, file=sys.stderr)

    case = contract_mod.load(case_dir)
    say(f"case_id={case['case_id']} papers={len(case['papers'])} task={case['task_kinds']}")

    judgments = None
    if judgments_path and os.path.isfile(judgments_path):
        try:
            with open(judgments_path, "r", encoding="utf-8-sig") as fh:
                judgments = json.load(fh)
            say(f"judgments loaded: {judgments_path}")
        except Exception as exc:
            judgments = None
            say(f"judgments ignored ({type(exc).__name__}: {exc}); continuing with the baseline")
    elif judgments_path:
        say(f"judgments path given but missing: {judgments_path}")

    if not case["papers"]:
        result = {
            "case_id": case["case_id"],
            "status": "unanswerable",
            "reason": "no PDF found in the case directory",
            "uncertainty": [{"kind": "input", "detail": "no paper material was provided"}],
            "task_kinds": case["task_kinds"],
            "sections": [],
            "paper_card": {},
            "knowledge_points": [],
            "anchors": [],
            "verification": {"anchors_total": 0, "anchors_verified": 0, "anchors_failed": 0, "coverage": 0.0},
            "provenance": {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "skill_version": SKILL_VERSION},
            "change_log": case["notes"],
        }
        result["notes_markdown"] = f"# 閺冪姵纭剁憴锝嗙€芥潏鎾冲弳\n\n{result['reason']}\n"
        contract_mod.apply_contract(result, case["contract"]["fields"])
        _write_json(os.path.join(out_dir, "result.json"), result)
        _write_views(result, out_dir, rich)
        say("no paper: wrote an unanswerable result")
        return result

    pdf_path = case["papers"][0]["path"]
    say(f"pdf={pdf_path}")
    doc = pdfx.extract(pdf_path, max_pages=max_pages)
    say(f"extract tier={doc.get('tier')} pages={len(doc.get('pages', []))} "
        f"sections={len(doc.get('sections', []))} status={doc.get('status')}")

    result = compose.build(doc, case, judgments=judgments, pdf_path=pdf_path, rich=rich)

    if do_verify:
        summary = anchor_mod.verify(result["anchors"], doc, pdf_path)
        result["verification"] = summary
        say(f"verify anchors={summary['anchors_total']} ok={summary['anchors_verified']} "
            f"failed={summary['anchors_failed']} coverage={summary['coverage']}")
        if summary["anchors_failed"]:
            result["status"] = "partial"
            result["uncertainty"].append({
                "kind": "anchor_failures",
                "detail": f"{summary['anchors_failed']} anchor(s) did not resolve back to the page",
                "items": summary["failures"][:5],
            })
    else:
        result["verification"] = {"anchors_total": len(result["anchors"]), "skipped": True}

    if len(case["papers"]) > 1:
        result["uncertainty"].append({
            "kind": "input",
            "detail": f"{len(case['papers']) - 1} additional PDF(s) present but only the first was noted",
            "files": [os.path.basename(p["path"]) for p in case["papers"][1:]],
        })

    result.setdefault("provenance", {})["skill_version"] = SKILL_VERSION
    result["provenance"]["elapsed_s"] = round(time.time() - t0, 2)
    result["provenance"]["contract_source"] = case["contract"]["source"]
    contract_mod.apply_contract(result, case["contract"]["fields"])
    result["notes_markdown"] = compose.render_markdown(result)

    # ---- artifacts -------------------------------------------------------
    _write_json(os.path.join(out_dir, "result.json"), result)
    _write_views(result, out_dir, rich)
    _write_json(os.path.join(out_dir, "paper_card.json"), result["paper_card"])
    _write_anchors_jsonl(os.path.join(out_dir, "anchors.jsonl"), result["anchors"])
    _write_kp_csv(os.path.join(out_dir, "knowledge_points.csv"), result["knowledge_points"])

    artifacts = []
    for name in ("result.json", "notes.md", "notes.html", "paper_card.json",
                 "anchors.jsonl", "knowledge_points.csv"):
        path = os.path.join(out_dir, name)
        if os.path.isfile(path):
            artifacts.append({"path": name, "bytes": os.path.getsize(path), "sha256": _sha256(path)})
    _write_json(os.path.join(out_dir, "manifest.json"), {
        "skill": "paper-notes",
        "skill_version": SKILL_VERSION,
        "case_id": case["case_id"],
        "paper": {"file": os.path.basename(pdf_path), "sha256": doc.get("meta", {}).get("sha256"),
                  "pages": len(doc.get("pages", [])), "tier": doc.get("tier")},
        "contract": {"source": case["contract"]["source"], "declared": [f["name"] for f in case["contract"]["fields"]]},
        "artifacts": artifacts,
        "generated_at": result["provenance"]["generated_at"],
    })
    with open(os.path.join(out_dir, "run.log"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(log + case["notes"]) + "\n")

    say(f"done status={result['status']} sections={len(result['sections'])} "
        f"knowledge_points={len(result['knowledge_points'])}")
    return result


def verify_only(out_dir: str) -> dict:
    result_path = os.path.join(out_dir, "result.json")
    if not os.path.isfile(result_path):
        raise SystemExit(f"no result.json under {out_dir}")
    with open(result_path, "r", encoding="utf-8") as fh:
        result = json.load(fh)
    paper = result.get("paper", {}).get("file")
    candidates = [os.path.join(out_dir, paper or "")]
    # the original PDF is not copied into the output; verification needs it
    pdf_path = next((c for c in candidates if c and os.path.isfile(c)), None)
    if not pdf_path:
        raise SystemExit("original PDF not found next to the outputs; run `run` with --pdf available")
    summary = anchor_mod.verify(result["anchors"], {}, pdf_path)
    result["verification"] = summary
    _write_json(result_path, result)
    return summary


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="notes.py", description="chapter-aligned, anchored paper notes")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="extract a case and write notes")
    p_run.add_argument("--case-dir", default="/input")
    p_run.add_argument("--out", default="/app/output")
    p_run.add_argument("--judgments", default=None)
    p_run.add_argument("--max-pages", type=int, default=None)
    p_run.add_argument("--no-verify", action="store_true")
    p_run.add_argument("--rich", action="store_true", help="also emit objects, synopsis and notes.html")

    p_ext = sub.add_parser("extract", help="only dump the layout-aware extraction")
    p_ext.add_argument("--pdf", required=True)
    p_ext.add_argument("--out", required=True)
    p_ext.add_argument("--max-pages", type=int, default=None)

    p_ver = sub.add_parser("verify", help="re-verify anchors of an existing result")
    p_ver.add_argument("--out", default="/app/output")

    p_brief = sub.add_parser("brief", help="print a compact evidence pack for one model pass")
    p_brief.add_argument("--case-dir", default="/input")
    p_brief.add_argument("--per-section", type=int, default=3)
    p_brief.add_argument("--max-sections", type=int, default=60)

    args = parser.parse_args(argv)
    try:
        if args.cmd == "run":
            result = run(args.case_dir, args.out, args.judgments, args.max_pages, not args.no_verify, args.rich)
            print(json.dumps({
                "status": result["status"],
                "case_id": result["case_id"],
                "sections": len(result.get("sections", [])),
                "anchors": len(result.get("anchors", [])),
                "verification": result.get("verification", {}).get("coverage"),
                "out": args.out,
            }, ensure_ascii=False))
            return 0 if result["status"] in ("success", "partial") else 1
        if args.cmd == "extract":
            doc = pdfx.extract(args.pdf, max_pages=args.max_pages)
            _write_json(args.out, doc)
            print(json.dumps({"tier": doc.get("tier"), "sections": len(doc.get("sections", [])),
                              "pages": len(doc.get("pages", []))}, ensure_ascii=False))
            return 0 if doc.get("ok") else 1
        if args.cmd == "verify":
            print(json.dumps(verify_only(args.out), ensure_ascii=False))
            return 0
        if args.cmd == "brief":
            print(brief(args.case_dir, args.per_section, args.max_sections))
            return 0
    except SystemExit:
        raise
    except Exception as exc:  # keep a machine-readable failure
        traceback.print_exc()
        print(json.dumps({"status": "error", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))


