import json
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from atlas.cortex.adapters.zcode import collect_zcode
from atlas.cortex.db import CortexDB
from atlas.cortex.journals import TZ_CN, build_day_digest_corpus, upsert_journal
from atlas.cortex.models import UnifiedEvent, UnifiedSession
from atlas.cortex.quality import is_machine_message, repair_zcode_events
from atlas.cortex.seed_initial import repair_seed_metadata, seed_initial_data

pytestmark = pytest.mark.unit
DAY = "2000-01-01"
START = datetime(2026, 12, 19, tzinfo=TZ_CN).timestamp()


@pytest.fixture
def db(tmp_path):
    store = CortexDB(tmp_path / "test.sqlite")
    try:
        yield store
    finally:
        store.close()


@pytest.mark.parametrize("text", [
    "<total_tokens>42", "<task-notification>", "<subagent-message id='foo'>",
    "<system-reminder>", "The user hasn't heard from you in a while.",
    "The TodoWrite tool hasn't been used recently", "You are powered by the model named X",
])
def test_machine(text):
    assert is_machine_message("  " + text)
    assert not is_machine_message("请解释 " + text)


def test_import(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    folder = tmp_path / ".zcode/cli/db"
    folder.mkdir(parents=True)
    conn = sqlite3.connect(folder / "db.sqlite")
    conn.executescript("""
        CREATE TABLE session(id,directory,path,title,time_created,time_updated,
                             summary_additions,summary_deletions,summary_files);
        INSERT INTO session VALUES ('s','','','',1000,2000,0,0,0);
        CREATE TABLE message(id,session_id,time_created,data,sequence);
        INSERT INTO message VALUES ('m','s',1000,'{"role":"user"}',1);
        CREATE TABLE part(message_id,session_id,time_created,data,sequence);
    """)
    for i, text in enumerate(["<system-reminder>hello", "问题"]):
        conn.execute("INSERT INTO part VALUES ('m','s',1000,?,?)",
                     (json.dumps(dict(type="text", text=text)), i))
    conn.commit()
    conn.close()
    session, = collect_zcode("local", {})[1]
    assert session.title == "问题"
    assert [e.role for e in session.events] == ["system", "user"]


def test_digest_and_repair(db):
    events = [UnifiedEvent(0, "user", "message", START - 1, "昨天"),
              UnifiedEvent(1, "user", "message", START, "开头"),
              UnifiedEvent(2, "user", "message", START + 1, "<total_tokens>42")]
    events.extend(UnifiedEvent(i, "assistant", "message", START + i, "中间" * 300)
                  for i in range(3, 120))
    events.extend([UnifiedEvent(120, "user", "message", START + 120, "最终要求"),
                   UnifiedEvent(121, "assistant", "message", START + 121, "最终结果"),
                   UnifiedEvent(122, "user", "message", START + 86400, "明天")])
    db.upsert_session(UnifiedSession("zcode:s", "zcode", "d", "s", "标题", "", "",
                                     START - 1, START + 86400, "", events=events))
    # Recreate legacy rows after the current write-time classifier has run.
    db.conn.execute("UPDATE events SET role='user', event_type='message' WHERE seq=2")
    db.conn.execute("UPDATE sessions SET turn_count=5")
    db.conn.commit()
    body, cites = build_day_digest_corpus(db, DAY, 900)
    assert len(body) <= 900 and cites[0]["time"] == "00:00"
    assert all(t in body for t in ("开头", "最终要求", "最终结果"))
    assert all(t not in body for t in ("昨天", "明天", "<total_tokens>"))
    assert repair_zcode_events(db.conn) == 1
    assert repair_zcode_events(db.conn) == 0
    assert db.conn.in_transaction
    assert db.conn.execute("SELECT turn_count FROM sessions").fetchone()[0] == 4
    assert db.conn.execute("SELECT text_content FROM events WHERE role='system'").fetchone()[0] == "<total_tokens>42"


def test_seed(db):
    seed_initial_data(db)
    conn = db.conn
    assert not conn.execute("SELECT 1 FROM habits WHERE status='active' OR source='manual'").fetchone()
    assert not conn.execute("SELECT 1 FROM journals WHERE status='verified'").fetchone()
    conn.execute("UPDATE journals SET model_used='gemini-neon-high', status='verified'")
    conn.execute("UPDATE journals SET narrative='编辑' WHERE date=?", (DAY,))
    conn.execute("UPDATE habits SET source='manual', status='active', locked=1 WHERE source='seed'")
    conn.execute("UPDATE habits SET version=2 WHERE id='hab-zh-direct'")
    assert repair_seed_metadata(conn) == 6
    assert repair_seed_metadata(conn) == 0
    assert conn.execute("SELECT source FROM habits WHERE version=2").fetchone()[0] == "manual"
    assert conn.execute("SELECT count(*) FROM habits WHERE locked=1 AND status='active'").fetchone()[0] == 6
    result = upsert_journal(db, dict(date=DAY, user_notes="补充"))["journal"]
    assert result["narrative"] == "编辑" and result["status"] == "verified"


def test_generated_draft(db, monkeypatch):
    from io import BytesIO
    from atlas.cortex import journals

    upsert_journal(db, {"date": DAY, "user_notes": "我的补充", "status": "verified"})
    monkeypatch.setattr(journals, "build_day_digest_corpus", lambda *_: ("sample", []))
    response = {"choices": [{"message": {"content": '{"title":"test","narrative":"draft"}'}}]}
    monkeypatch.setattr(journals.urllib.request, "urlopen",
                        lambda *a, **kw: BytesIO(json.dumps(response).encode()))
    result = journals.generate_journal_with_llm(db, DAY, "https://example.invalid", "test", "model")
    assert result["journal"]["status"] == "draft"
    assert result["journal"]["user_notes"] == "我的补充"
