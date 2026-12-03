"""Тесты без обращения к модели: чтение файлов, верификатор цитат, правила, полный прогон в режиме replay.

Запуск: python -m pytest -q
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures"
sys.path.insert(0, str(ROOT))

from tz_auditor.loader import LoaderError, load_document  # noqa: E402
from tz_auditor.rules import run_rules  # noqa: E402
from tz_auditor.verify import QuoteIndex  # noqa: E402

DOC = ROOT / "docs" / "requirements.md"


def test_load_markdown():
    d = load_document(str(DOC))
    assert d.fmt == "md" and len(d.lines) > 100


@pytest.mark.parametrize("name", ["requirements.pdf", "requirements.docx", "cp1251.txt"])
def test_load_good_files(name):
    d = load_document(str(FIX / name))
    assert len(d.text) > 100


@pytest.mark.parametrize("name", ["scan.pdf", "encrypted.pdf", "truncated.pdf", "garbage.pdf",
                                  "empty.md", "binary.txt", "fake.docx", "old.doc", "missing.md"])
def test_bad_files_give_clear_error(name):
    with pytest.raises(LoaderError):
        load_document(str(FIX / name))


def test_quote_verifier():
    qi = QuoteIndex(load_document(str(DOC)))
    ok, lines, _ = qi.find("Месяц определяется по дате совершения покупки в Алматы.")
    assert ok and lines
    ok, _, _ = qi.find("Этой фразы в документе нет и никогда не было")
    assert not ok


def test_rules_find_signals():
    titles = " ".join(f.title for f in run_rules(load_document(str(DOC))))
    assert "RULE-NFR" in titles and "RULE-UNITS" in titles


def test_full_pipeline_replay(tmp_path):
    env = dict(os.environ, LLM_PROVIDER="replay", REPLAY_DIR=str(FIX / "replay"))
    out = tmp_path / "report.md"
    r = subprocess.run([sys.executable, "-m", "tz_auditor", str(DOC), str(out), "--no-cache"],
                       cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stdout + r.stderr
    text = out.read_text("utf-8")
    for section in ("Паспорт прогона", "Как агент нарезал", "Проверка каждого требования",
                    "Проверка всего набора", "Уточняющие вопросы", "Сводка", "Итог"):
        assert section in text
    assert (tmp_path / "report.html").exists() and (tmp_path / "report.json").exists()


def test_web_upload_and_clarify_replay(tmp_path, monkeypatch):
    """Сайт: загрузка → проверка → раунд уточнения; битый файл → понятная ошибка."""
    import json
    import threading
    import time
    import urllib.request
    from http.server import ThreadingHTTPServer

    from tz_auditor import web

    monkeypatch.setenv("LLM_PROVIDER", "replay")
    monkeypatch.setenv("REPLAY_DIR", str(FIX / "replay"))
    monkeypatch.setattr(web, "RUNS", tmp_path / "runs")
    web.Config.load(False)
    web.STORE = web.Store()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def call(path, data=None, headers=None):
        req = urllib.request.Request(base + path, data=data, headers=headers or {}, method="POST" if data else "GET")
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))

    def wait(rid):
        for _ in range(300):
            r = call(f"/api/runs/{rid}")
            if r["status"] in ("done", "error"):
                return r
            time.sleep(0.1)
        raise AssertionError("проверка не завершилась")

    try:
        run = call("/api/upload", DOC.read_bytes(), {"X-Filename": DOC.name})
        r = wait(run["id"])
        assert r["status"] == "done" and len(r["versions"]) == 1, r
        q = call(f"/api/runs/{run['id']}/v/0")["questions"][0]["qid"]
        call(f"/api/runs/{run['id']}/answers", json.dumps({"answers": {q: "б"}}).encode("utf-8"))
        time.sleep(0.2)
        r = wait(run["id"])
        assert len(r["versions"]) == 2 and r["versions"][1]["resolved"] >= 1, r

        bad = call("/api/upload", (FIX / "fake.docx").read_bytes(), {"X-Filename": "fake.docx"})
        r = wait(bad["id"])
        assert r["status"] == "error" and "DOCX" in r["error"]
    finally:
        srv.shutdown()


def test_web_public_mode_isolation_code_and_exports(tmp_path, monkeypatch):
    """Публичный режим: код доступа, каждый видит только свои проверки; выгрузки Word/Jira; отмена."""
    import json
    import threading
    import time
    import urllib.error
    import urllib.request
    from http.cookiejar import CookieJar
    from http.server import ThreadingHTTPServer

    from tz_auditor import web

    monkeypatch.setenv("LLM_PROVIDER", "replay")
    monkeypatch.setenv("REPLAY_DIR", str(FIX / "replay"))
    monkeypatch.setenv("ACCESS_CODE", "jury2026")
    monkeypatch.setattr(web, "RUNS", tmp_path / "runs")
    web.Config.load(True)
    web.STORE = web.Store()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def browser():
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))

        def call(path, data=None, headers=None, raw=False):
            req = urllib.request.Request(base + path, data=data, headers=headers or {},
                                         method="POST" if data is not None else "GET")
            with op.open(req, timeout=30) as r:
                body = r.read()
                return body if raw else json.loads(body.decode("utf-8"))
        return call

    try:
        a, b = browser(), browser()
        try:
            a("/api/runs")
            raise AssertionError("без кода доступ должен быть закрыт")
        except urllib.error.HTTPError as exc:
            assert exc.code == 401
        a("/?code=jury2026", raw=True)  # вход по ссылке из QR-кода
        b("/api/code", json.dumps({"code": "jury2026"}).encode())
        b("/", raw=True)
        run = a("/api/upload", DOC.read_bytes(), {"X-Filename": DOC.name})
        for _ in range(300):
            r = a(f"/api/runs/{run['id']}")
            if r["status"] in ("done", "error"):
                break
            time.sleep(0.1)
        assert r["status"] == "done", r
        assert run["id"] in {x["id"] for x in a("/api/runs")}
        assert run["id"] not in {x["id"] for x in b("/api/runs")}  # чужие проверки не видны
        try:
            b(f"/api/runs/{run['id']}")
            raise AssertionError("чужая проверка должна быть недоступна")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
        docx = a(f"/api/runs/{run['id']}/export/0.report.docx", raw=True)
        fixed = a(f"/api/runs/{run['id']}/export/0.fixed.docx", raw=True)
        jira = a(f"/api/runs/{run['id']}/export/0.jira.csv", raw=True).decode("utf-8-sig")
        assert docx[:2] == b"PK" and fixed[:2] == b"PK" and jira.startswith("Summary,")
        a(f"/api/runs/{run['id']}/delete", b"")
        assert run["id"] not in {x["id"] for x in a("/api/runs")}
    finally:
        srv.shutdown()
        monkeypatch.delenv("ACCESS_CODE")
        web.Config.load(False)
