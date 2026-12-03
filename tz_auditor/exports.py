"""Выгрузки отчёта для сайта: отчёт в Word, ТЗ с правками агента, задачи для Jira, сравнение версий ТЗ.

Все функции принимают отчёт в виде словаря (report.json) и возвращают байты файла или словарь.
"""

from __future__ import annotations

import csv
import io
import re

from docx import Document as DocxDocument
from docx.enum.text import WD_COLOR_INDEX
from docx.shared import Pt, RGBColor

SEV = {"critical": "Критично", "major": "Существенно", "minor": "Незначительно"}
VERDICT = {"нет": "Нельзя начинать", "условно": "Условно", "да": "Можно начинать"}
JIRA_PRIORITY = {"critical": "Highest", "major": "High", "minor": "Low"}


def _verdict(data: dict) -> str:
    v = data.get("verdict_after_clarification") or (data.get("verdict") or {}).get("ready_for_development", "")
    return VERDICT.get(v, v or "—")


def _proposals(data: dict) -> dict[str, tuple[str, str]]:
    """fid → (вопрос, формулировка из ответа автора) для закрытых замечаний."""
    out: dict[str, tuple[str, str]] = {}
    for item in data.get("clarification_log") or []:
        text = (item.get("proposed_text") or "").strip()
        for fid in item.get("resolved_finding_ids") or []:
            if text and fid not in out:
                out[fid] = (item.get("qid", ""), text)
    return out


def _new_doc() -> DocxDocument:
    d = DocxDocument()
    st = d.styles["Normal"]
    st.font.name = "Calibri"
    st.font.size = Pt(11)
    return d


def _bytes(d: DocxDocument) -> bytes:
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def report_docx(data: dict) -> bytes:
    """Отчёт агента в Word: вердикт, замечания, вопросы и ответы, чек-лист."""
    p = data.get("passport") or {}
    findings = data.get("findings") or []
    resolved = set(data.get("resolved_finding_ids") or [])
    d = _new_doc()
    d.add_heading(f"Отчёт ТЗ-Аудитора: {p.get('document_title') or p.get('document_name', '')}", 0)
    d.add_paragraph(f"Документ: {p.get('document_name', '')} · проверка {p.get('run_started', '')} · "
                    f"модель {p.get('model', '')}")
    d.add_heading(f"Вердикт: {_verdict(data)}", 1)
    d.add_paragraph((data.get("verdict") or {}).get("summary", ""))
    if resolved:
        d.add_paragraph(f"Закрыто ответами автора ТЗ: {len(resolved)} из {len(findings)}.")
    fixes = (data.get("verdict") or {}).get("top_fixes") or []
    if fixes:
        d.add_heading("Что исправить в первую очередь", 2)
        for x in fixes:
            d.add_paragraph(re.sub(r"\s*\((fid|requirement_id)[^)]*\)\.?", "", x), style="List Number")

    d.add_heading(f"Замечания ({len(findings)})", 1)
    t = d.add_table(rows=1, cols=5)
    t.style = "Table Grid"
    for c, h in zip(t.rows[0].cells, ("№", "Важность", "Замечание", "Строки", "Статус")):
        c.text = h
        c.paragraphs[0].runs[0].bold = True
    for f in findings:
        r = t.add_row().cells
        r[0].text = f.get("fid", "")
        r[1].text = SEV.get(f.get("severity", ""), "")
        r[2].text = f.get("title", "")
        r[3].text = ", ".join(map(str, f.get("lines") or []))
        r[4].text = "закрыто" if f.get("fid") in resolved else "открыто"
    for f in findings:
        d.add_heading(f"{f.get('fid', '')}. {f.get('title', '')}", 2)
        d.add_paragraph(f"Важность: {SEV.get(f.get('severity', ''), '')} · правило {f.get('rule') or f.get('criterion', '')}"
                        f" · строки {', '.join(map(str, f.get('lines') or []))}")
        for q in f.get("quotes") or []:
            para = d.add_paragraph(f"«{q}»")
            para.runs[0].italic = True
        for label, key in (("Проблема", "description"), ("Риск для банка", "impact"),
                           ("Рекомендация", "recommendation"), ("Новая формулировка", "suggested_rewrite")):
            if f.get(key):
                para = d.add_paragraph()
                para.add_run(label + ": ").bold = True
                para.add_run(str(f[key]))

    qs = data.get("questions") or []
    if qs:
        d.add_heading(f"Вопросы автору ТЗ ({len(qs)})", 1)
        log = {x.get("qid"): x for x in data.get("clarification_log") or []}
        for q in qs:
            d.add_heading(f"{q.get('qid', '')} (раунд {q.get('round', 1)}): {q.get('question', '')}", 3)
            for o in q.get("options") or []:
                d.add_paragraph(o, style="List Bullet")
            if q.get("answer"):
                para = d.add_paragraph()
                para.add_run("Ответ: ").bold = True
                para.add_run(q["answer"])
                item = log.get(q.get("qid"))
                if item and item.get("proposed_text"):
                    para = d.add_paragraph()
                    para.add_run("Новый текст требования: ").bold = True
                    para.add_run(item["proposed_text"])

    cl = data.get("checklist") or []
    if cl:
        d.add_heading("Чек-лист ревью требований", 1)
        t = d.add_table(rows=1, cols=3)
        t.style = "Table Grid"
        for c, h in zip(t.rows[0].cells, ("Пункт", "Статус", "Обоснование")):
            c.text = h
            c.paragraphs[0].runs[0].bold = True
        for c in cl:
            r = t.add_row().cells
            r[0].text, r[1].text, r[2].text = c.get("item", ""), c.get("status", ""), c.get("justification", "")
    return _bytes(d)


def fixed_docx(data: dict, lines: list[str]) -> bytes:
    """ТЗ с правками агента: исходный текст; под строками с замечаниями — предлагаемая редакция.

    Зелёным — формулировка из ответа автора (замечание закрыто), жёлтым — рекомендация агента (открыто).
    Это черновик для аналитика, а не готовый документ: правки нужно перенести в оригинал и согласовать.
    """
    findings = data.get("findings") or []
    resolved = set(data.get("resolved_finding_ids") or [])
    props = _proposals(data)
    by_line: dict[int, list[dict]] = {}
    for f in findings:
        ln = (f.get("lines") or [0])[0]
        by_line.setdefault(ln, []).append(f)
    used_q: set[str] = set()

    d = _new_doc()
    d.add_heading("ТЗ с правками агента (черновик)", 0)
    d.add_paragraph(f"Исходный документ: {(data.get('passport') or {}).get('document_name', '')}. Под строками с "
                    f"замечаниями вставлены правки: зелёным — по ответам автора ТЗ (замечание закрыто), "
                    f"жёлтым — рекомендация агента (замечание открыто). Перенесите правки в оригинал и согласуйте.")
    for i, text in enumerate(lines, 1):
        if not text.strip():
            continue
        para = d.add_paragraph()
        para.paragraph_format.space_after = Pt(2)
        num = para.add_run(f"{i:>3}  ")
        num.font.color.rgb = RGBColor(0x94, 0xA3, 0xB8)
        para.add_run(text)
        for f in by_line.get(i, []):
            fid = f.get("fid", "")
            if fid in resolved and fid in props:
                qid, txt = props[fid]
                if qid in used_q:
                    continue
                used_q.add(qid)
                label, body, color = f"Правка по ответу на {qid} ({fid}): ", txt, WD_COLOR_INDEX.BRIGHT_GREEN
            else:
                body = f.get("suggested_rewrite") or f.get("recommendation") or ""
                if not body:
                    continue
                label, color = f"Рекомендация агента ({fid}, {SEV.get(f.get('severity', ''), '')}): ", WD_COLOR_INDEX.YELLOW
            fix = d.add_paragraph()
            fix.paragraph_format.left_indent = Pt(28)
            r1 = fix.add_run(label)
            r1.bold = True
            r1.font.highlight_color = color
            r2 = fix.add_run(body)
            r2.font.highlight_color = color
    return _bytes(d)


def jira_csv(data: dict) -> bytes:
    """Открытые замечания как задачи для импорта в Jira (CSV: Summary, Description, Priority, Labels)."""
    resolved = set(data.get("resolved_finding_ids") or [])
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Summary", "Description", "Priority", "Labels"])
    doc = (data.get("passport") or {}).get("document_name", "")
    for f in data.get("findings") or []:
        if f.get("fid") in resolved:
            continue
        desc = "\n".join(x for x in (
            f"Документ: {doc}, строки {', '.join(map(str, f.get('lines') or []))}",
            "Цитата: " + " | ".join(f"«{q}»" for q in f.get("quotes") or []),
            "Проблема: " + (f.get("description") or ""),
            "Риск: " + (f.get("impact") or "") if f.get("impact") else "",
            "Рекомендация: " + (f.get("recommendation") or ""),
            "Новая формулировка: " + (f.get("suggested_rewrite") or "") if f.get("suggested_rewrite") else "",
        ) if x)
        w.writerow([f"[{f.get('fid', '')}] {f.get('title', '')}"[:250], desc,
                    JIRA_PRIORITY.get(f.get("severity", ""), "Medium"),
                    "tz-auditor " + (f.get("rule") or "").replace(" ", "_")])
    return ("﻿" + buf.getvalue()).encode("utf-8")  # BOM: Excel и Jira читают кириллицу


def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"[а-яёa-z0-9-]{4,}", (s or "").lower())}


def compare(old: dict, new: dict) -> dict:
    """Сравнение проверок двух версий ТЗ: какие замечания старой версии больше не находятся.

    Сопоставление эвристическое: то же правило методики или заметно похожее название и цитаты.
    """
    olds, news = old.get("findings") or [], new.get("findings") or []
    used: set[int] = set()
    rows = []
    for f in olds:
        fw = _words(f.get("title", "") + " " + " ".join(f.get("quotes") or []))
        best, score = None, 0.0
        for j, g in enumerate(news):
            if j in used:
                continue
            gw = _words(g.get("title", "") + " " + " ".join(g.get("quotes") or []))
            sim = len(fw & gw) / max(1, min(len(fw), len(gw)))
            if f.get("rule") and f.get("rule") == g.get("rule"):
                sim += 0.35
            if sim > score:
                best, score = j, sim
        if best is not None and score >= 0.5:
            used.add(best)
            rows.append({"old": f.get("fid"), "title": f.get("title"), "severity": f.get("severity"),
                         "status": "осталось", "new": news[best].get("fid")})
        else:
            rows.append({"old": f.get("fid"), "title": f.get("title"), "severity": f.get("severity"),
                         "status": "больше не найдено", "new": ""})
    added = [{"new": g.get("fid"), "title": g.get("title"), "severity": g.get("severity")}
             for j, g in enumerate(news) if j not in used]
    return {"rows": rows, "added": added,
            "old_total": len(olds), "new_total": len(news),
            "fixed": sum(r["status"] == "больше не найдено" for r in rows),
            "old_verdict": _verdict(old), "new_verdict": _verdict(new)}
