"""Сайт ТЗ-Аудитора: загрузка ТЗ, живая проверка, отчёт и раунды уточнения в браузере.

    python -m tz_auditor.web            # откроет http://localhost:8000
    python -m tz_auditor.web --port 8080 --no-browser

Работает на вашем компьютере: ключ модели берётся из .env и в браузер не передаётся.
Каждая проверка хранится в папке runs/<id>/: исходный файл, отчёты раундов r0, r1, r2… и журнал.
Готовые прогоны из reports/ (кейс банка: report → report_v2 → report_v3) показываются как примеры.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import shutil
import sys
import threading
import traceback
import uuid
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from .clarify import apply_round
from .config import ConfigError, load_settings
from .llm import LLMError
from .loader import LoaderError, load_document
from .pipeline import Auditor
from .report import write_reports
from .schemas import AuditResult

ROOT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).resolve().parent / "static"
RUNS = ROOT / "runs"
ALLOWED = {".pdf", ".docx", ".doc", ".md", ".txt", ".html", ".htm"}
MAX_BYTES = 50 * 1024 * 1024
STEP_RE = re.compile(r"^(\d+)/10\s+(.*)")

# Готовые прогоны, которые показываются как примеры (если файлы есть в reports/).
EXAMPLES = [
    ("case-bcc", "Кейс банка: уведомление о расходах по карте",
     ["reports/report.json", "reports/report_v2.json", "reports/report_v3.json"]),
    ("case-bcc-clean", "Кейс банка: прогон на чистом компьютере",
     ["reports/clean-machine/report.json"]),
    ("kopilka", "Пример команды: копилка с округлением",
     ["reports/kopilka/report.json"]),
]
# Файлы, которые можно проверить одной кнопкой (если они есть).
# Названия примеров из папки examples/; остальные файлы оттуда показываются по имени.
EXAMPLE_TITLES = {
    "kopilka.docx": "Копилка: округление покупок",
    "autoplatezh.docx": "Автоплатёж по кредиту",
    "keshbek.pdf": "Кешбэк по категориям",
    "perevod.md": "Перевод по номеру телефона",
}
SAMPLES = [
    ("docs/requirements.md", "ТЗ кейса банка", "проверка займёт 10–15 минут; повторно — быстрее, из кэша"),
    ("tests/fixtures/encrypted.pdf", "PDF с паролем", "битый файл: ответ сразу"),
    ("tests/fixtures/truncated.pdf", "Обрезанный PDF", "битый файл: ответ сразу"),
    ("tests/fixtures/scan.pdf", "Скан без текста", "битый файл: ответ сразу"),
    ("tests/fixtures/fake.docx", "Переименованный файл", "битый файл: ответ сразу"),
    ("tests/fixtures/old.doc", "Старый формат .doc", "битый файл: ответ сразу"),
]


def resolve_src(path: str) -> str:
    """Путь к документу из паспорта отчёта: мог быть записан на другом компьютере или с обратными слэшами."""
    if not path:
        return path
    p = Path(path.replace("\\", "/"))
    if p.exists():
        return str(p)
    parts = p.parts
    for i in range(len(parts)):  # хвост пути относительно корня проекта: …/docs/requirements.md
        cand = ROOT.joinpath(*parts[i:])
        if cand.exists():
            return str(cand)
    return str(p)


def samples() -> list[tuple[str, str, str]]:
    """ТЗ кейса, все документы из examples/ и битые файлы из тестов — то, что есть на диске."""
    items = [SAMPLES[0]]
    ex = ROOT / "examples"
    if ex.is_dir():
        for p in sorted(ex.iterdir()):
            if p.is_file() and p.suffix.lower() in ALLOWED:
                items.append((f"examples/{p.name}", EXAMPLE_TITLES.get(p.name, p.stem),
                              f"{p.suffix[1:].upper()} · новый документ, которого агент не видел"))
    items += SAMPLES[1:]
    return [(p, t, n) for p, t, n in items if (ROOT / p).exists()]


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _summary(data: dict, n: int) -> dict:
    """Короткая сводка версии отчёта для истории раундов."""
    findings = data.get("findings", [])
    resolved = set(data.get("resolved_finding_ids") or [])
    v = data.get("verdict_after_clarification") or (data.get("verdict") or {}).get("ready_for_development", "")
    qs = data.get("questions", [])
    sev = {}
    for f in findings:
        sev[f.get("severity", "")] = sev.get(f.get("severity", ""), 0) + 1
    return {
        "n": n,
        "total": len(findings),
        "resolved": len(resolved),
        "verdict": v,
        "questions": len(qs),
        "pending": sum(1 for q in qs if not q.get("answer")),
        "severity": sev,
        "model": (data.get("passport") or {}).get("model", ""),
    }


class Run:
    def __init__(self, rid: str, meta: dict | None = None):
        self.id = rid
        self.dir = RUNS / rid
        self.lock = threading.Lock()
        m = meta or {}
        self.name = m.get("name", "")
        self.src = m.get("src", "")
        self.kind = m.get("kind", "live")
        self.created = m.get("created", _now())
        self.status = m.get("status", "queued")
        if self.status in ("running", "clarifying", "queued"):  # сервер перезапускали посреди работы
            self.status = "error" if not m.get("versions") else "done"
            self.error = m.get("error") or "Проверка прервалась: сервер был перезапущен. Нажмите «Повторить»."
        else:
            self.error = m.get("error", "")
        self.step = m.get("step", 0)
        self.step_title = m.get("step_title", "")
        self.versions = m.get("versions", [])
        self.started = m.get("started", "")
        self.finished = m.get("finished", "")
        self.lines: list[str] = []
        lp = self.dir / "run.log"
        if lp.exists():
            self.lines = lp.read_text("utf-8", errors="replace").splitlines()[-400:]

    # ---- состояние ----
    def meta(self) -> dict:
        return {k: getattr(self, k) for k in ("name", "src", "kind", "created", "status", "error", "step",
                                               "step_title", "versions", "started", "finished")}

    def save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "meta.json").write_text(json.dumps(self.meta(), ensure_ascii=False, indent=1), "utf-8")

    def public(self, log_tail: int = 0) -> dict:
        with self.lock:
            d = {"id": self.id, **self.meta()}
            if log_tail:
                d["log"] = self.lines[-log_tail:]
        return d

    def log(self, msg: str) -> None:
        line = f"[{datetime.now():%H:%M:%S}] {msg}"
        print(f"[{self.id[:8]}] {line}", flush=True)
        with self.lock:
            self.lines.append(line)
            m = STEP_RE.match(msg.strip())
            if m:
                self.step, self.step_title = int(m.group(1)), m.group(2)
            elif msg.startswith("Раунд"):
                self.step_title = msg
            self.dir.mkdir(parents=True, exist_ok=True)
            with (self.dir / "run.log").open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def set(self, **kw) -> None:
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)
            self.save()

    def version_path(self, n: int) -> Path:
        return self.dir / f"r{n}.json"

    def latest(self) -> dict:
        return json.loads(self.version_path(len(self.versions) - 1).read_text("utf-8"))

    def add_version(self) -> None:
        n = len(self.versions)
        data = json.loads(self.version_path(n).read_text("utf-8"))
        with self.lock:
            self.versions.append({**_summary(data, n), "created": _now()})
            self.save()


class Store:
    def __init__(self):
        self.runs: dict[str, Run] = {}
        self.lock = threading.Lock()
        RUNS.mkdir(exist_ok=True)
        for d in sorted(RUNS.iterdir()):
            mp = d / "meta.json"
            if d.is_dir() and mp.exists():
                try:
                    self.runs[d.name] = Run(d.name, json.loads(mp.read_text("utf-8")))
                except Exception:  # noqa: BLE001
                    pass
        self.seed_examples()

    def seed_examples(self) -> None:
        for rid, title, files in EXAMPLES:
            paths = [ROOT / f for f in files]
            if rid in self.runs or not all(p.exists() for p in paths):
                continue
            run = Run(rid, {"name": title, "kind": "example", "status": "done"})
            run.dir.mkdir(parents=True, exist_ok=True)
            for n, p in enumerate(paths):
                shutil.copyfile(p, run.version_path(n))
                html = p.with_suffix(".html")
                if html.exists():
                    shutil.copyfile(html, run.dir / f"r{n}.html")
                data = json.loads(p.read_text("utf-8"))
                run.versions.append({**_summary(data, n), "created": data.get("passport", {}).get("run_started", "")})
            first = json.loads(paths[0].read_text("utf-8")).get("passport", {})
            run.src = resolve_src(first.get("document_path", ""))
            run.created = first.get("run_started", _now())
            run.finished = run.created
            log = paths[0].with_suffix(".log")
            if log.exists():
                shutil.copyfile(log, run.dir / "run.log")
                run.lines = log.read_text("utf-8", errors="replace").splitlines()[-400:]
            run.step, run.step_title = 10, "Готово"
            run.save()
            self.runs[rid] = run

    def new_run(self, name: str, src: Path) -> Run:
        rid = datetime.now().strftime("%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        run = Run(rid, {"name": name, "src": str(src), "kind": "live", "status": "queued"})
        run.save()
        with self.lock:
            self.runs[rid] = run
        return run

    def copy_run(self, src: Run) -> Run:
        run = self.new_run(src.name + " — уточнение", Path(src.src))
        for p in src.dir.glob("r*.*"):
            shutil.copyfile(p, run.dir / p.name)
        if (src.dir / "run.log").exists():
            shutil.copyfile(src.dir / "run.log", run.dir / "run.log")
            run.lines = list(src.lines)
        run.set(versions=[dict(v) for v in src.versions], status="done", step=10, step_title="Готово",
                started=src.started, finished=src.finished)
        return run

    def list(self) -> list[dict]:
        items = [r.public() for r in self.runs.values()]
        ex = [r for r in items if r["kind"] == "example"]
        live = sorted([r for r in items if r["kind"] != "example"], key=lambda r: r["created"], reverse=True)
        return ex + live


STORE: Store | None = None


# ---------------- фоновые задачи ----------------

def _fail(run: Run, exc: Exception) -> None:
    if isinstance(exc, LoaderError):
        msg = f"Файл не удалось прочитать: {exc}"
    elif isinstance(exc, ConfigError):
        msg = f"Ошибка настройки: {exc}"
    elif isinstance(exc, LLMError):
        msg = (f"Модель не ответила: {exc}. Нажмите «Повторить»: уже полученные ответы "
               f"сохранены в кэше и не будут запрошены снова.")
    else:
        msg = f"Непредвиденная ошибка: {exc}"
        run.log(traceback.format_exc())
    run.log("ОШИБКА: " + msg)
    run.set(status="error", error=msg, finished=_now())


def audit_job(run: Run) -> None:
    run.set(status="running", error="", started=_now(), step=0, step_title="Запуск", versions=[])
    try:
        run.log("1/10 Чтение документа")
        load_document(run.src)  # битый файл — понятная ошибка сразу, до обращения к модели
        settings = load_settings(None)
        run.log(f"ТЗ-Аудитор: документ {Path(run.src).name}, модель {settings.model} ({settings.provider})")
        auditor = Auditor(settings, log=run.log)
        result, doc = auditor.run(run.src)
        write_reports(result, doc, str(run.dir / "r0.md"))
        run.add_version()
        v = result.verdict
        run.log(f"Итог: требований {len(result.requirements)}, замечаний {len(result.findings)}, "
                f"разработка: {v.ready_for_development}.")
        run.set(status="done", step=10, step_title="Готово", finished=_now())
    except Exception as exc:  # noqa: BLE001
        _fail(run, exc)


def clarify_job(run: Run, answers: dict[str, str]) -> None:
    run.set(status="clarifying", error="", step_title="Пересматриваю выводы по ответам")
    try:
        result = AuditResult.model_validate(run.latest())
        doc = load_document(resolve_src(run.src))
        settings = load_settings(None)
        auditor = Auditor(settings, log=run.log)
        result, new_q, resolved, open_f = apply_round(auditor, result, doc, answers, run.log)
        n = len(run.versions)
        write_reports(result, doc, str(run.dir / f"r{n}.md"))
        run.add_version()
        run.log(f"Итог раунда: закрыто {len(resolved)} из {len(result.findings)}; "
                f"разработку начинать: {result.verdict_after_clarification}; новых вопросов: {len(new_q)}.")
        run.set(status="done", step_title="Готово", finished=_now())
    except Exception as exc:  # noqa: BLE001
        _fail(run, exc)
        if run.versions:
            run.set(status="done")  # прежняя версия отчёта остаётся доступной


def start(target, *args) -> None:
    threading.Thread(target=target, args=args, daemon=True).start()


# ---------------- HTTP ----------------

class Handler(BaseHTTPRequestHandler):
    server_version = "TZAuditor/1"

    def log_message(self, fmt, *args):  # тише в консоли
        pass

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def err(self, msg: str, code: int = 400) -> None:
        self.json({"error": msg}, code)

    def body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BYTES:
            raise ValueError("Файл слишком большой. Предел: 50 МБ.")
        return self.rfile.read(n) if n else b""

    def run_or_404(self, rid: str) -> Run | None:
        run = STORE.runs.get(rid)
        if not run:
            self.err("Проверка не найдена", 404)
        return run

    # ---- GET ----
    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        parts = [unquote(p) for p in path.strip("/").split("/") if p]
        try:
            if not parts or parts == ["index.html"]:
                return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            if parts[0] != "api":
                return self.err("Не найдено", 404)
            if parts[1:] == ["health"]:
                try:
                    s = load_settings(None)
                    return self.json({"ok": True, "provider": s.provider, "model": s.model,
                                      "fallbacks": s.fallback_models or []})
                except ConfigError as exc:
                    return self.json({"ok": False, "error": str(exc)})
            if parts[1:] == ["runs"]:
                return self.json(STORE.list())
            if parts[1:] == ["samples"]:
                return self.json([{"path": p, "title": t, "note": n} for p, t, n in samples()])
            if len(parts) >= 3 and parts[1] == "runs":
                run = self.run_or_404(parts[2])
                if not run:
                    return
                if len(parts) == 3:
                    return self.json(run.public(log_tail=300))
                if parts[3] == "v" and len(parts) == 5 and parts[4].isdigit():
                    p = run.version_path(int(parts[4]))
                    if not p.exists():
                        return self.err("Версия не найдена", 404)
                    return self._send(200, p.read_bytes(), "application/json; charset=utf-8")
                if parts[3] == "doc":
                    try:
                        doc = load_document(resolve_src(run.src))
                        return self.json({"name": doc.name, "lines": doc.lines})
                    except LoaderError as exc:
                        return self.json({"name": Path(run.src).name, "lines": [], "error": str(exc)})
                if parts[3] == "file" and len(parts) == 5 and re.fullmatch(r"r\d+\.(html|md|json)|run\.log", parts[4]):
                    p = run.dir / parts[4]
                    if not p.exists():
                        return self.err("Файл не найден", 404)
                    ctype = mimetypes.guess_type(p.name)[0] or "text/plain"
                    if p.suffix in (".md", ".log"):
                        ctype = "text/plain"
                    return self._send(200, p.read_bytes(), ctype + "; charset=utf-8")
            return self.err("Не найдено", 404)
        except BrokenPipeError:
            pass
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self.err(f"Ошибка сервера: {exc}", 500)

    # ---- POST ----
    def do_POST(self):  # noqa: N802
        u = urlparse(self.path)
        parts = [unquote(p) for p in u.path.strip("/").split("/") if p]
        try:
            if parts[:2] == ["api", "upload"]:
                name = unquote(self.headers.get("X-Filename", "")) or "document.md"
                name = re.sub(r"[^\w.\- ()«»—]+", "_", Path(name).name)[:120] or "document.md"
                if Path(name).suffix.lower() not in ALLOWED:
                    return self.err("Поддерживаются PDF, DOCX, MD, TXT, HTML.")
                data = self.body()
                run = STORE.new_run(name, Path("."))
                src = run.dir / ("source" + Path(name).suffix.lower())
                src.write_bytes(data)
                run.set(src=str(src))
                start(audit_job, run)
                return self.json(run.public())
            if parts[:2] == ["api", "sample"]:
                req = json.loads(self.body() or b"{}")
                rel = req.get("path", "")
                if rel not in {p for p, _, _ in samples()}:
                    return self.err("Пример не найден", 404)
                run = STORE.new_run(Path(rel).name, ROOT / rel)
                start(audit_job, run)
                return self.json(run.public())
            if len(parts) == 4 and parts[:2] == ["api", "runs"]:
                run = self.run_or_404(parts[2])
                if not run:
                    return
                if run.status in ("running", "clarifying"):
                    return self.err("Проверка ещё идёт, подождите.", 409)
                if parts[3] == "retry":
                    if run.kind == "example":
                        return self.err("Это готовый пример. Загрузите файл, чтобы проверить заново.")
                    start(audit_job, run)
                    return self.json(run.public())
                if parts[3] == "answers":
                    if not run.versions:
                        return self.err("Сначала дождитесь отчёта.")
                    req = json.loads(self.body() or b"{}")
                    answered = {q["qid"] for q in run.latest().get("questions", []) if q.get("answer")}
                    answers = {str(k): str(v).strip() for k, v in (req.get("answers") or {}).items()
                               if str(v).strip() and k not in answered}
                    if not answers:
                        return self.err("Нет новых ответов: впишите хотя бы один.")
                    if run.kind == "example":
                        run = STORE.copy_run(run)  # готовый пример не меняем: уточняем его копию
                    start(clarify_job, run, answers)
                    return self.json(run.public())
            return self.err("Не найдено", 404)
        except ValueError as exc:
            return self.err(str(exc))
        except BrokenPipeError:
            pass
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self.err(f"Ошибка сервера: {exc}", 500)


def main(argv: list[str] | None = None) -> int:
    global STORE
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    ap = argparse.ArgumentParser(prog="python -m tz_auditor.web", description="Сайт ТЗ-Аудитора")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1",
                    help="127.0.0.1 — только этот компьютер; 0.0.0.0 — доступ из локальной сети")
    ap.add_argument("--no-browser", action="store_true", help="не открывать браузер автоматически")
    args = ap.parse_args(argv)

    os.chdir(ROOT)  # .env, docs/, reports/ ищутся от корня проекта
    STORE = Store()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://localhost:{args.port}"
    print(f"ТЗ-Аудитор: сайт запущен — {url}\nОстановить: Ctrl+C", flush=True)
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("Сайт остановлен.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
