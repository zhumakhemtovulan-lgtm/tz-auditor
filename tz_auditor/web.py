"""Сайт ТЗ-Аудитора: загрузка ТЗ, живая проверка, отчёт и раунды уточнения в браузере.

    python -m tz_auditor.web                     # на своём компьютере: http://localhost:8000
    python -m tz_auditor.web --public            # публичный режим (для жюри и хостинга)

Ключ модели берётся из .env (или из настроек хостинга) и в браузер не передаётся.
Каждая проверка хранится в папке runs/<id>/: исходный файл, отчёты раундов r0, r1, r2… и журнал.
Готовые прогоны из reports/ показываются как примеры.

Публичный режим (--public или PUBLIC=1):
  - каждый посетитель видит только свои проверки (метка в cookie браузера);
  - очередь: одновременно идут не больше MAX_ACTIVE_RUNS проверок (по умолчанию 2), остальные ждут;
  - лимит на посетителя: MAX_RUNS_PER_VISITOR проверок (по умолчанию 5);
  - код доступа ACCESS_CODE (если задан): входить по ссылке …/?code=КОД, например из QR-кода;
  - проверки старше KEEP_HOURS часов (по умолчанию 24) удаляются.
"""

from __future__ import annotations

import argparse
import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import exports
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
STEP_RE = re.compile(r"^(\d+)/10\s+(.*)")
DONE_RE = re.compile(r"^✓ (\d+)/10")


class Config:
    """Настройки сайта; в публичном режиме — из переменных окружения хостинга."""
    public = False
    access_code = ""
    max_active = 2
    max_per_visitor = 5
    keep_hours = 24.0
    max_bytes = 50 * 1024 * 1024
    manual_hours = 3.0  # допущение команды: ручная проверка одного ТЗ, часов

    @classmethod
    def load(cls, public: bool) -> None:
        cls.public = public or os.getenv("PUBLIC", "") in ("1", "true", "yes")
        cls.access_code = os.getenv("ACCESS_CODE", "").strip()
        cls.max_active = max(1, int(os.getenv("MAX_ACTIVE_RUNS", "2")))
        cls.max_per_visitor = max(1, int(os.getenv("MAX_RUNS_PER_VISITOR", "5")))
        cls.keep_hours = float(os.getenv("KEEP_HOURS", "24"))
        cls.max_bytes = int(float(os.getenv("MAX_UPLOAD_MB", "10" if cls.public else "50")) * 1024 * 1024)
        cls.manual_hours = float(os.getenv("MANUAL_REVIEW_HOURS", "3"))


# Готовые прогоны, которые показываются как примеры (если файлы есть в reports/).
EXAMPLES = [
    ("case-bcc", "Кейс банка: уведомление о расходах по карте",
     ["reports/report.json", "reports/report_v2.json", "reports/report_v3.json"]),
    ("case-bcc-clean", "Кейс банка: прогон на чистом компьютере",
     ["reports/clean-machine/report.json"]),
    ("kopilka", "Пример команды: копилка с округлением",
     ["reports/kopilka/report.json"]),
]
EXAMPLE_TITLES = {
    "kopilka.docx": "Копилка: округление покупок",
    "autoplatezh.docx": "Автоплатёж по кредиту",
    "keshbek.pdf": "Кешбэк по категориям",
    "perevod.md": "Перевод по номеру телефона",
}
SAMPLES = [
    ("docs/requirements.md", "ТЗ кейса банка", "проверка займёт несколько минут; повторно — быстрее, из кэша"),
    ("tests/fixtures/encrypted.pdf", "PDF с паролем", "битый файл: ответ сразу"),
    ("tests/fixtures/truncated.pdf", "Обрезанный PDF", "битый файл: ответ сразу"),
    ("tests/fixtures/scan.pdf", "Скан без текста", "битый файл: ответ сразу"),
    ("tests/fixtures/fake.docx", "Переименованный файл", "битый файл: ответ сразу"),
    ("tests/fixtures/old.doc", "Старый формат .doc", "битый файл: ответ сразу"),
]


class Cancelled(Exception):
    pass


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
    sev: dict[str, int] = {}
    for f in findings:
        sev[f.get("severity", "")] = sev.get(f.get("severity", ""), 0) + 1
    p = data.get("passport") or {}
    return {
        "n": n, "total": len(findings), "resolved": len(resolved), "verdict": v,
        "questions": len(qs), "pending": sum(1 for q in qs if not q.get("answer")),
        "severity": sev, "model": p.get("model", ""), "duration_sec": p.get("duration_sec", 0),
    }


class Run:
    def __init__(self, rid: str, meta: dict | None = None, loaded: bool = False):
        self.id = rid
        self.dir = RUNS / rid
        self.lock = threading.Lock()
        self.cancel = False
        m = meta or {}
        self.name = m.get("name", "")
        self.src = m.get("src", "")
        self.kind = m.get("kind", "live")
        self.owner = m.get("owner", "")
        self.parent = m.get("parent", "")
        self.created = m.get("created", _now())
        self.created_ts = m.get("created_ts", time.time())
        self.status = m.get("status", "queued")
        if loaded and self.status in ("running", "clarifying", "queued"):  # сервер перезапускали посреди работы
            self.status = "error" if not m.get("versions") else "done"
            self.error = ("Проверка прервалась: сервер был перезапущен. Нажмите «Повторить»." if not m.get("versions")
                          else "Раунд уточнения прервался: сервер был перезапущен. Отправьте ответы ещё раз.")
        else:
            self.error = m.get("error", "")
        self.step = m.get("step", 0)
        self.step_title = m.get("step_title", "")
        self.active: list[int] = []
        self.done: list[int] = m.get("done", [])
        self.versions = m.get("versions", [])
        self.started = m.get("started", "")
        self.finished = m.get("finished", "")
        self.lines: list[str] = []
        lp = self.dir / "run.log"
        if lp.exists():
            self.lines = lp.read_text("utf-8", errors="replace").splitlines()[-400:]

    # ---- состояние ----
    FIELDS = ("name", "src", "kind", "owner", "parent", "created", "created_ts", "status", "error", "step",
              "step_title", "done", "versions", "started", "finished")

    def meta(self) -> dict:
        return {k: getattr(self, k) for k in self.FIELDS}

    def save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "meta.json").write_text(json.dumps(self.meta(), ensure_ascii=False, indent=1), "utf-8")

    def public(self, log_tail: int = 0) -> dict:
        with self.lock:
            d = {"id": self.id, **{k: v for k, v in self.meta().items() if k not in ("owner", "src")},
                 "active": list(self.active), "doc_name": Path(self.src).name if self.src else ""}
            if log_tail:
                d["log"] = self.lines[-log_tail:]
        if self.status == "queued":
            d["queue_pos"] = STORE.queue_position(self) if STORE else 0
        return d

    def log(self, msg: str) -> None:
        if self.cancel:
            raise Cancelled()
        line = f"[{datetime.now():%H:%M:%S}] {msg}"
        print(f"[{self.id[:8]}] {line}", flush=True)
        with self.lock:
            self.lines.append(line)
            text = msg.strip()
            m, d = STEP_RE.match(text), DONE_RE.match(text)
            if m:
                n = int(m.group(1))
                if n not in (5, 6):  # шаги 5–6 идут вместе с 4-м; остальные — по очереди
                    for a in list(self.active):
                        if a < n:
                            self.active.remove(a)
                            self.done.append(a)
                if n not in self.active:
                    self.active.append(n)
                self.step = max(self.step, n)
                self.step_title = m.group(2)
            elif d:
                n = int(d.group(1))
                if n in self.active:
                    self.active.remove(n)
                if n not in self.done:
                    self.done.append(n)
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

    def version(self, n: int) -> dict:
        return json.loads(self.version_path(n).read_text("utf-8"))

    def latest(self) -> dict:
        return self.version(len(self.versions) - 1)

    def add_version(self) -> None:
        n = len(self.versions)
        data = self.version(n)
        with self.lock:
            self.versions.append({**_summary(data, n), "created": _now()})
            self.save()


class Store:
    def __init__(self):
        self.runs: dict[str, Run] = {}
        self.lock = threading.Lock()
        self.slots = threading.Semaphore(Config.max_active)
        RUNS.mkdir(parents=True, exist_ok=True)
        for d in sorted(RUNS.iterdir()):
            mp = d / "meta.json"
            if d.is_dir() and mp.exists():
                try:
                    self.runs[d.name] = Run(d.name, json.loads(mp.read_text("utf-8")), loaded=True)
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
            run.step, run.step_title, run.done = 10, "Готово", list(range(1, 11))
            run.save()
            self.runs[rid] = run

    def new_run(self, name: str, src: Path, owner: str = "", parent: str = "") -> Run:
        rid = datetime.now().strftime("%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        run = Run(rid, {"name": name, "src": str(src), "kind": "live", "status": "queued",
                        "owner": owner, "parent": parent})
        run.save()
        with self.lock:
            self.runs[rid] = run
        return run

    def copy_run(self, src: Run, owner: str) -> Run:
        run = self.new_run(src.name + " — уточнение", Path(src.src), owner)
        for p in src.dir.glob("r*.*"):
            shutil.copyfile(p, run.dir / p.name)
        if (src.dir / "run.log").exists():
            shutil.copyfile(src.dir / "run.log", run.dir / "run.log")
            run.lines = list(src.lines)
        run.set(versions=[dict(v) for v in src.versions], status="done", step=10, step_title="Готово",
                done=list(range(1, 11)), started=src.started, finished=src.finished)
        return run

    def visible(self, run: Run, owner: str) -> bool:
        return run.kind == "example" or not Config.public or run.owner == owner

    def list(self, owner: str) -> list[dict]:
        items = [r.public() for r in list(self.runs.values()) if self.visible(r, owner)]
        ex = [r for r in items if r["kind"] == "example"]
        live = sorted([r for r in items if r["kind"] != "example"], key=lambda r: r["created"], reverse=True)
        return ex + live

    def count_owner(self, owner: str) -> int:
        return sum(1 for r in self.runs.values() if r.kind == "live" and r.owner == owner)

    def queue_position(self, run: Run) -> int:
        queued = sorted((r for r in self.runs.values() if r.status == "queued"), key=lambda r: r.created_ts)
        return next((i for i, r in enumerate(queued, 1) if r.id == run.id), 0)

    def delete(self, run: Run) -> None:
        with self.lock:
            self.runs.pop(run.id, None)
        shutil.rmtree(run.dir, ignore_errors=True)

    def cleanup(self) -> None:
        """Публичный режим: удалить проверки старше KEEP_HOURS часов."""
        if not Config.public:
            return
        limit = time.time() - Config.keep_hours * 3600
        for r in list(self.runs.values()):
            if r.kind == "live" and r.created_ts < limit and r.status not in ("running", "clarifying", "queued"):
                self.delete(r)


STORE: Store | None = None


# ---------------- фоновые задачи ----------------

def _fail(run: Run, exc: Exception) -> None:
    if isinstance(exc, Cancelled):
        run.cancel = False
        run.lines.append(f"[{datetime.now():%H:%M:%S}] Проверка отменена.")
        run.set(status="cancelled", error="Проверка отменена.", finished=_now(), active=[])
        return
    if isinstance(exc, LoaderError):
        msg = f"Файл не удалось прочитать: {exc}"
    elif isinstance(exc, ConfigError):
        msg = f"Ошибка настройки: {exc}"
    elif isinstance(exc, LLMError):
        msg = (f"Модель не ответила: {exc}. Нажмите «Повторить»: уже полученные ответы "
               f"сохранены в кэше и не будут запрошены снова.")
    else:
        msg = f"Непредвиденная ошибка: {exc}"
        traceback.print_exc()
    try:
        run.log("ОШИБКА: " + msg)
    except Cancelled:
        pass
    run.set(status="error", error=msg, finished=_now(), active=[])


def _with_slot(run: Run, fn) -> None:
    """Очередь: ждать свободного места (MAX_ACTIVE_RUNS), потом выполнить задачу."""
    while not STORE.slots.acquire(timeout=1.0):
        if run.cancel:
            _fail(run, Cancelled())
            if run.versions:
                run.set(status="done")
            return
    try:
        if run.cancel:
            raise Cancelled()
        fn()
    except Exception as exc:  # noqa: BLE001
        _fail(run, exc)
        if run.versions and run.status in ("error", "cancelled"):
            run.set(status="done")  # прежняя версия отчёта остаётся доступной, ошибка видна сверху
    finally:
        STORE.slots.release()


def audit_job(run: Run) -> None:
    def work():
        run.set(status="running", error="", started=_now(), step=0, step_title="Запуск", versions=[],
                active=[], done=[])
        load_document(run.src)  # битый файл — понятная ошибка сразу, до обращения к модели
        settings = load_settings(None)
        run.log(f"ТЗ-Аудитор: документ {run.name}, модель {settings.model}, "
                f"одновременных запросов: {settings.parallel}")
        auditor = Auditor(settings, log=run.log)
        result, doc = auditor.run(run.src)
        write_reports(result, doc, str(run.dir / "r0.md"))
        run.add_version()
        run.log(f"Итог: требований {len(result.requirements)}, замечаний {len(result.findings)}, "
                f"разработка: {result.verdict.ready_for_development}.")
        run.set(status="done", step=10, step_title="Готово", finished=_now(), active=[],
                done=list(range(1, 11)))
    _with_slot(run, work)


def clarify_job(run: Run, answers: dict[str, str]) -> None:
    def work():
        run.set(status="clarifying", error="", step_title="Пересматриваю выводы по ответам")
        result = AuditResult.model_validate(run.latest())
        doc = load_document(resolve_src(run.src))
        auditor = Auditor(load_settings(None), log=run.log)
        result, new_q, resolved, _ = apply_round(auditor, result, doc, answers, run.log)
        n = len(run.versions)
        write_reports(result, doc, str(run.dir / f"r{n}.md"))
        run.add_version()
        run.log(f"Итог раунда: закрыто {len(resolved)} из {len(result.findings)}; "
                f"разработку начинать: {result.verdict_after_clarification}; новых вопросов: {len(new_q)}.")
        run.set(status="done", step_title="Готово", finished=_now())
    _with_slot(run, work)


def start(target, *args) -> None:
    threading.Thread(target=target, args=args, daemon=True).start()


# ---------------- HTTP ----------------

class Handler(BaseHTTPRequestHandler):
    server_version = "TZAuditor/2"

    def log_message(self, fmt, *args):  # тише в консоли
        pass

    # ---- посетитель и доступ ----
    def _cookies(self) -> SimpleCookie:
        c = SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except Exception:  # noqa: BLE001
            pass
        return c

    def visitor(self) -> str:
        c = self._cookies()
        v = c["tzv"].value if "tzv" in c else ""
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", v or ""):
            v = getattr(self, "_new_visitor", "") or secrets.token_urlsafe(18)
            self._new_visitor = v
        return v

    def authorized(self) -> bool:
        if not Config.access_code:
            return True
        c = self._cookies()
        given = c["tzc"].value if "tzc" in c else ""
        return hmac.compare_digest(given, Config.access_code)

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if getattr(self, "_new_visitor", ""):
            self.send_header("Set-Cookie", f"tzv={self._new_visitor}; Path=/; Max-Age=2592000; SameSite=Lax; HttpOnly")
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
        if n > Config.max_bytes:
            raise ValueError(f"Файл слишком большой. Предел: {Config.max_bytes // (1024 * 1024)} МБ.")
        return self.rfile.read(n) if n else b""

    def run_or_404(self, rid: str) -> Run | None:
        run = STORE.runs.get(rid)
        if not run or not STORE.visible(run, self.visitor()):
            self.err("Проверка не найдена (или открыта в другом браузере)", 404)
            return None
        return run

    def download(self, data: bytes, name: str, ctype: str) -> None:
        self._send(200, data, ctype, {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    # ---- GET ----
    def do_GET(self):  # noqa: N802
        u = urlparse(self.path)
        parts = [unquote(p) for p in u.path.strip("/").split("/") if p]
        try:
            if not parts or parts == ["index.html"]:
                cookies = []
                code = (parse_qs(u.query).get("code") or [""])[0]
                if code and Config.access_code and hmac.compare_digest(code, Config.access_code):
                    cookies.append(f"tzc={quote(code)}; Path=/; Max-Age=2592000; SameSite=Lax; HttpOnly")
                self.visitor()
                if cookies:  # вход по ссылке из QR-кода: запомнить код и убрать его из адреса
                    if getattr(self, "_new_visitor", ""):
                        cookies.append(f"tzv={self._new_visitor}; Path=/; Max-Age=2592000; SameSite=Lax; HttpOnly")
                    self.send_response(302)
                    self.send_header("Location", "/")
                    for c in cookies:
                        self.send_header("Set-Cookie", c)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            if parts[0] != "api":
                return self.err("Не найдено", 404)
            if parts[1:] == ["config"]:
                return self.json({"public": Config.public, "authorized": self.authorized(),
                                  "needCode": bool(Config.access_code), "maxActive": Config.max_active,
                                  "maxPerVisitor": Config.max_per_visitor, "keepHours": Config.keep_hours,
                                  "maxMb": Config.max_bytes // (1024 * 1024), "manualHours": Config.manual_hours,
                                  "mine": STORE.count_owner(self.visitor())})
            if not self.authorized():
                return self.err("Нужен код доступа", 401)
            owner = self.visitor()
            if parts[1:] == ["health"]:
                try:
                    s = load_settings(None)
                    return self.json({"ok": True, "provider": s.provider, "model": s.model, "parallel": s.parallel})
                except ConfigError as exc:
                    return self.json({"ok": False, "error": str(exc)})
            if parts[1:] == ["runs"]:
                STORE.cleanup()
                return self.json(STORE.list(owner))
            if parts[1:] == ["samples"]:
                return self.json([{"path": p, "title": t, "note": n} for p, t, n in samples()])
            if len(parts) >= 3 and parts[1] == "runs":
                run = self.run_or_404(parts[2])
                if not run:
                    return
                if len(parts) == 3:
                    return self.json(run.public(log_tail=300))
                sub = parts[3]
                if sub == "v" and len(parts) == 5 and parts[4].isdigit():
                    p = run.version_path(int(parts[4]))
                    if not p.exists():
                        return self.err("Версия не найдена", 404)
                    return self._send(200, p.read_bytes(), "application/json; charset=utf-8")
                if sub == "doc":
                    try:
                        doc = load_document(resolve_src(run.src))
                        return self.json({"name": doc.name, "lines": doc.lines})
                    except LoaderError as exc:
                        return self.json({"name": Path(run.src).name, "lines": [], "error": str(exc)})
                if sub == "file" and len(parts) == 5 and re.fullmatch(r"r\d+\.(html|md|json)|run\.log", parts[4]):
                    p = run.dir / parts[4]
                    if not p.exists():
                        return self.err("Файл не найден", 404)
                    ctype = mimetypes.guess_type(p.name)[0] or "text/plain"
                    if p.suffix in (".md", ".log"):
                        ctype = "text/plain"
                    return self._send(200, p.read_bytes(), ctype + "; charset=utf-8")
                if sub == "export" and len(parts) == 5:
                    m = re.fullmatch(r"(\d+)\.(report\.docx|fixed\.docx|jira\.csv|json)", parts[4])
                    if not m or not run.version_path(int(m.group(1))).exists():
                        return self.err("Не найдено", 404)
                    n, kind = int(m.group(1)), m.group(2)
                    data = run.version(n)
                    stem = Path(run.name).stem or "tz"
                    if kind == "report.docx":
                        return self.download(exports.report_docx(data), f"Отчёт — {stem}.docx",
                                             "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
                    if kind == "fixed.docx":
                        doc = load_document(resolve_src(run.src))
                        return self.download(exports.fixed_docx(data, doc.lines), f"ТЗ с правками агента — {stem}.docx",
                                             "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
                    if kind == "jira.csv":
                        return self.download(exports.jira_csv(data), f"Jira — {stem}.csv", "text/csv; charset=utf-8")
                    return self.download(run.version_path(n).read_bytes(), f"{stem}.json", "application/json")
                if sub == "compare":
                    if not run.parent or run.parent not in STORE.runs or not run.versions:
                        return self.err("Нет предыдущей версии для сравнения", 404)
                    par = STORE.runs[run.parent]
                    if not par.versions:
                        return self.err("У предыдущей версии нет отчёта", 404)
                    return self.json({"parent": par.public(), **exports.compare(par.latest(), run.version(0))})
            return self.err("Не найдено", 404)
        except BrokenPipeError:
            pass
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self.err(f"Ошибка сервера: {exc}", 500)

    # ---- POST ----
    def _can_start(self, owner: str) -> str:
        if Config.public and STORE.count_owner(owner) >= Config.max_per_visitor:
            return (f"Лимит демо: не больше {Config.max_per_visitor} проверок с одного браузера. "
                    f"Удалите старую проверку, чтобы запустить новую.")
        return ""

    def do_POST(self):  # noqa: N802
        u = urlparse(self.path)
        parts = [unquote(p) for p in u.path.strip("/").split("/") if p]
        try:
            if parts[:2] == ["api", "code"]:
                code = str(json.loads(self.body() or b"{}").get("code", "")).strip()
                if Config.access_code and hmac.compare_digest(code, Config.access_code):
                    return self._send(200, b'{"ok":true}', "application/json",
                                      {"Set-Cookie": f"tzc={quote(code)}; Path=/; Max-Age=2592000; SameSite=Lax; HttpOnly"})
                return self.err("Неверный код", 403)
            if not self.authorized():
                return self.err("Нужен код доступа", 401)
            owner = self.visitor()
            if parts[:2] == ["api", "upload"]:
                if msg := self._can_start(owner):
                    return self.err(msg, 429)
                name = unquote(self.headers.get("X-Filename", "")) or "document.md"
                name = re.sub(r"[^\w.\- ()«»—]+", "_", Path(name).name)[:120] or "document.md"
                if Path(name).suffix.lower() not in ALLOWED:
                    return self.err("Поддерживаются PDF, DOCX, MD, TXT, HTML.")
                data = self.body()
                if not data:
                    return self.err("Пустой файл.")
                parent = unquote(self.headers.get("X-Parent", ""))
                if parent and (parent not in STORE.runs or not STORE.visible(STORE.runs[parent], owner)):
                    parent = ""
                run = STORE.new_run(name, Path("."), owner, parent)
                src = run.dir / ("source" + Path(name).suffix.lower())
                src.write_bytes(data)
                run.set(src=str(src))
                start(audit_job, run)
                return self.json(run.public())
            if parts[:2] == ["api", "sample"]:
                if msg := self._can_start(owner):
                    return self.err(msg, 429)
                rel = json.loads(self.body() or b"{}").get("path", "")
                if rel not in {p for p, _, _ in samples()}:
                    return self.err("Пример не найден", 404)
                run = STORE.new_run(Path(rel).name, ROOT / rel, owner)
                start(audit_job, run)
                return self.json(run.public())
            if len(parts) == 4 and parts[:2] == ["api", "runs"]:
                run = self.run_or_404(parts[2])
                if not run:
                    return
                action = parts[3]
                if action == "cancel":
                    if run.status in ("running", "clarifying", "queued"):
                        run.cancel = True
                        return self.json({"ok": True})
                    return self.err("Проверка уже завершена.")
                if action == "delete":
                    if run.kind == "example":
                        return self.err("Готовый пример удалить нельзя.")
                    if run.status in ("running", "clarifying", "queued"):
                        return self.err("Сначала отмените проверку.", 409)
                    STORE.delete(run)
                    return self.json({"ok": True})
                if run.status in ("running", "clarifying", "queued"):
                    return self.err("Проверка ещё идёт, подождите.", 409)
                if action == "retry":
                    if run.kind == "example":
                        return self.err("Это готовый пример. Загрузите файл, чтобы проверить заново.")
                    run.cancel = False
                    run.set(status="queued", error="")
                    start(audit_job, run)
                    return self.json(run.public())
                if action == "answers":
                    if not run.versions:
                        return self.err("Сначала дождитесь отчёта.")
                    req = json.loads(self.body() or b"{}")
                    answered = {q["qid"] for q in run.latest().get("questions", []) if q.get("answer")}
                    answers = {str(k): str(v).strip()[:2000] for k, v in (req.get("answers") or {}).items()
                               if str(v).strip() and k not in answered}
                    if not answers:
                        return self.err("Нет новых ответов: впишите хотя бы один.")
                    if run.kind == "example":
                        if msg := self._can_start(owner):
                            return self.err(msg, 429)
                        run = STORE.copy_run(run, owner)  # готовый пример не меняем: уточняем его копию
                    run.set(status="queued")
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
    hosted = bool(os.getenv("PORT"))  # хостинг (Render и т. п.) задаёт порт в переменной PORT
    ap = argparse.ArgumentParser(prog="python -m tz_auditor.web", description="Сайт ТЗ-Аудитора")
    ap.add_argument("--port", type=int, default=int(os.getenv("PORT", "8000")))
    ap.add_argument("--host", default="0.0.0.0" if hosted else "127.0.0.1",
                    help="127.0.0.1 — только этот компьютер; 0.0.0.0 — доступ из сети")
    ap.add_argument("--public", action="store_true", help="публичный режим: личные проверки, очередь, лимиты")
    ap.add_argument("--no-browser", action="store_true", help="не открывать браузер автоматически")
    args = ap.parse_args(argv)

    os.chdir(ROOT)  # .env, docs/, reports/ ищутся от корня проекта
    Config.load(args.public)
    STORE = Store()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://localhost:{args.port}"
    mode = "публичный режим" if Config.public else "локальный режим"
    print(f"ТЗ-Аудитор: сайт запущен — {url} ({mode})"
          + (", вход по коду доступа" if Config.access_code else "") + "\nОстановить: Ctrl+C", flush=True)
    if not args.no_browser and not hosted:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("Сайт остановлен.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
