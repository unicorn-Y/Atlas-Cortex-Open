import json

import pytest

from atlas.cortex.db import CortexDB
from atlas.cortex.lessons import extract_lessons
from atlas.cortex.models import UnifiedEvent, UnifiedSession

pytestmark = pytest.mark.unit


@pytest.fixture
def db(tmp_path):
    store = CortexDB(tmp_path / "test.sqlite")
    yield store
    store.close()


def event(seq, output="", args="pytest test_a.py", tool="shell", kind="command", error=False):
    return UnifiedEvent(seq, "tool", kind, 100 + seq, tool_name=tool, tool_args=args,
                        tool_output=output, is_error=error)


def save(db, sid, *events):
    db.upsert_session(UnifiedSession(sid, "codex", "local", sid, "test", "", "", 100, 200,
                                     "", events=list(events)))


def test_pair_uses_only_outcome_fragments(db):
    args = "pytest test_a.py --password PRIVATE"
    save(db, "s", event(1, "exit code: 1", args),
         event(2, "ModuleNotFoundError: PRIVATE", args, error=True),
         event(3, "PRIVATE", args, kind="reasoning"),
         event(4, "=== 4 passed in 2s ===\nPRIVATE", args), event(5, "exit code: 0", args))
    expected = [dict(session_id="s", failure_seq=2, success_seq=4, tool="shell",
                     problem="ModuleNotFoundError", result="4 passed", timestamp=104)]
    assert extract_lessons(db, ["s", "s"]) == expected
    assert extract_lessons(db, ["s"]) == expected
    assert extract_lessons(db, []) == []
    assert extract_lessons(db, ["s"], limit=0) == []
    assert not db.conn.execute("SELECT count(*) FROM habits").fetchone()[0]


def test_scope_target_and_ambiguous_output(db):
    save(db, "a", event(1, "exit code: 1"), event(2, "exit code: 0", "pytest test_b.py"),
         event(3, "exit code: 0", tool="bash"), event(4, "done"), event(5, "1 failed, 2 passed"),
         event(6, "exit code: 0", error=True), event(7, "exit code: 0", kind="reasoning"))
    save(db, "b", event(1, "exit code: 0"))
    save(db, "other", event(1, "exit code: 1"), event(2, "exit code: 0"))
    assert extract_lessons(db, ["a", "b"]) == []
    assert extract_lessons(db, ["other"])[0]["result"] == "退出码 0"


def test_adjacent_results_and_sorting(db):
    def edit(seq, path):
        return event(seq, args=json.dumps(dict(filePath=path)), tool="edit", kind="file_change")

    def result(seq, output):
        return event(seq, output, args="", tool="", kind="tool_result")

    save(db, "s", edit(1, "a"), result(2, "Permission denied"),
         edit(3, "b"), result(4, "updated successfully"),
         edit(5, "a"), result(7, "updated successfully"),
         edit(8, "a"), result(9, "updated successfully"))
    save(db, "t", event(1, '{"exit_code":2}'), event(2, '{"exit_code":0}'))
    pairs = extract_lessons(db, ["t", "s"])
    assert [(p["failure_seq"], p["success_seq"]) for p in pairs] == [(2, 9), (1, 2)]
    assert extract_lessons(db, ["t", "s"], 1) == pairs[:1]
