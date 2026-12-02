# -*- coding: utf-8 -*-
"""月の予定（広告の計画書）を PDF にする。会社向けの一般的な資料なので、承認のお願いは書かない。

使い方:
  python scripts/plan_pdf.py --month 2026-12 [--out reports/...pdf]

内容は copy/plans/<月>.json に書く:
  {"title", "sub", "lead",
   "sections": [{"h": 見出し, "text": 段落 or [段落...], "bullets": [...],
                 "table": {"header": [...], "rows": [[...]], "widths_mm": [...]}, "notes": [...]}]}
見た目は週次・月次レポート（scripts/weekly_report.py）と同じ部品を使う。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location("weekly_report", ROOT / "scripts" / "weekly_report.py")
wr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wr)

from reportlab.lib.pagesizes import A4  # noqa: E402
from reportlab.lib.units import mm  # noqa: E402
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer  # noqa: E402

S = wr.S


def build(month: str, out: Path) -> None:
    d = json.loads((ROOT / "copy" / "plans" / f"{month}.json").read_text(encoding="utf-8"))
    story = [Paragraph(d["title"], S["title"]), Paragraph(d.get("sub", ""), S["sub"]), Spacer(1, 3 * mm)]
    if d.get("lead"):
        story.append(wr.boxed([Paragraph(d["lead"], S["lead"])]))
    for sec in d["sections"]:
        block = [Paragraph(sec["h"], S["h1"])]
        text = sec.get("text")
        for t in ([text] if isinstance(text, str) else (text or [])):
            block.append(Paragraph(t, S["body"]))
            block.append(Spacer(1, 1.5 * mm))
        for b in sec.get("bullets", []):
            block.append(Paragraph(b, S["bullet"], bulletText="■"))
        tb = sec.get("table")
        if tb:
            rows = [tb["header"]] + tb["rows"]
            block.append(Spacer(1, 1.5 * mm))
            block.append(wr.table([[Paragraph(str(c), S["cell"]) for c in r] for r in rows],
                                  [w * mm for w in tb["widths_mm"]], align_right_from=99))
        for n in sec.get("notes", []):
            block.append(Paragraph(n, S["note"]))
        # 表が長い節はページをまたいでよい。短い節は見出しと中身を離さない
        story.extend(block if tb and len(tb["rows"]) > 12 else [KeepTogether(block)])

    def _footer(canvas, doc):
        canvas.saveState()
        canvas.setFont(wr.FONT, 7.5)
        canvas.setFillColor(wr.GREY)
        canvas.drawString(15 * mm, 9 * mm, d.get("footer", d["title"]))
        canvas.drawRightString(195 * mm, 9 * mm, str(doc.page))
        canvas.restoreState()

    out.parent.mkdir(parents=True, exist_ok=True)
    SimpleDocTemplate(str(out), pagesize=A4, topMargin=16 * mm, bottomMargin=16 * mm,
                      leftMargin=15 * mm, rightMargin=15 * mm, title=d["title"]
                      ).build(story, onFirstPage=_footer, onLaterPages=_footer)
    print(f"PDFを生成: {out}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", required=True)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    build(a.month, Path(a.out) if a.out else ROOT / "reports" / f"広告の予定_{a.month}.pdf")
