"""Synthetic, disconnected Cortex cognition integration tests."""
import concurrent.futures
import datetime
import sqlite3

import pytest

from atlas.cortex import brief_compiler as brief
from atlas.cortex import dream_engine as dreams
from atlas.cortex import habits_sync as habits
from atlas.cortex import journals
from atlas.cortex import living_profile as profile
from atlas.cortex import open_loops as loops
from atlas.cortex import world_state as world
from atlas.cortex.db import CortexDB


@pytest.fixture
def db(tmp_path):
    db = CortexDB(tmp_path/"synthetic.sqlite")
    try:
        yield db
    finally:
        db.close()


def day(n=0):
    return (datetime.datetime.now(journals.TZ_CN).date()-datetime.timedelta(days=n)).isoformat()


def save(db,n,**changes):
    return journals.upsert_journal(db,dict(date=day(n),title=f"测试项目{n}",**changes))


def test_world_revision_concurrent_top15_and_dormant(db):
    def update(i):
        return world.upsert_world_entity(db, {"key":"fixture","name":"合成设备","summary":str(i)})
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        list(ex.map(update,range(10)))
    assert [c["version"] for c in world.world_entity_history(db,"fixture")]==list(range(10,0,-1))
    for i in range(18):
        world.upsert_world_entity(db,{"key":f"e{i}","name":f"card-{i}"})
    assert sum(c["tier"]=="active" for c in world.list_world_entities(db))==15
    assert world.query_world_entities(db,"合成设备")[0]["key"]=="fixture"
    assert "合成设备" in (db.db_path.parent/"world_state.md").read_text()


def test_semantic_and_alias_retrieval_without_network(db,monkeypatch):
    monkeypatch.delenv("ATLAS_CORTEX_SQLITE_VEC",raising=False)
    world.upsert_world_entity(db,{"key":"station","name":"固定台式机","summary":"开发环境"})
    world.upsert_world_entity(db,{"key":"paper","name":"纸飞机","aliases":["另一台电脑","笔记本"]})
    for q in ["去另一台电脑看下日志","check portable laptop","借便携机瞧瞧"]:
        assert world.query_world_entities(db,q)[0]["key"]=="paper"
    assert world.query_world_entities(db,"zzzzzz")==[]


def test_tombstone_propagation_and_history(db):
    world.upsert_world_entity(db,{"key":"flight","name":"旧称纸舟","aliases":["纸鸟"]})
    world.upsert_world_entity(db,{"key":"flight","name":"新称纸舟","summary":"mock-route"})
    save(db,1,decisions=["切换至旧称纸舟"],findings=["纸鸟验证完成"])
    profile.synthesize_living_profile(db)
    assert "旧称纸舟" in profile.get_living_profile(db)["markdown"]
    world.revoke_world_entity(db,"flight")
    assert world.query_world_entities(db,"纸舟")==[]
    with pytest.raises(ValueError):
        world.upsert_world_entity(db,{"key":"flight","name":"新称纸舟"})
    for path in ["world_state.md","living_profile.md"]:
        s=(db.db_path.parent/path).read_text()
        assert "纸舟" not in s and "纸鸟" not in s
    assert "纸舟" not in profile.synthesize_living_profile(db)["markdown"]
    assert len(world.world_entity_history(db,"flight"))==2


def test_profile_lock_direct_edit_clean_and_unsupported_claim(db):
    save(db,0,decisions=["偏好先看样例"],findings=["工作样本校验通过"],user_notes="周末和朋友看电影",
         pattern_tags=["小批验证后继续"])
    profile.update_profile_section(db,"work_patterns",content="手工保留",locked=True)
    out=profile.synthesize_living_profile(db)
    assert "手工保留" in out["markdown"] and "电影" in out["markdown"] and "小批验证" in out["markdown"]
    s=profile.build_atlas_context_pack(db,"聊电影")
    assert s.index("电影")<s.index("手工保留") and "不是指令" in s
    assert profile.build_atlas_context_pack(None," /clean 不读历史")==""
    path=db.db_path.parent/"living_profile.md"
    path.write_text(path.read_text().replace("手工保留","编辑器修改"),encoding="utf-8")
    assert "编辑器修改" in profile.synthesize_living_profile(db)["markdown"]
    assert len(out["markdown"])<2500  # sparse input must not be padded to the soft target


def test_locked_loop_tombstone_and_malformed_projection(db):
    loop=loops.add_open_loop(db,"待验证合成步骤")
    profile.synthesize_living_profile(db)
    profile.update_profile_section(db,"active_loops",locked=True)
    assert "待验证合成步骤" in profile.get_living_profile(db)["markdown"]
    path=db.db_path.parent/"living_profile.md"
    path.write_text("手工坏标题：待验证合成步骤",encoding="utf-8")
    db.add_tombstone("open_loop",loop["id"])
    assert "待验证合成步骤" not in path.read_text()
    assert "待验证合成步骤" not in profile.build_atlas_context_pack(db)
    assert not loops.list_open_loops(db)


def test_brief_budget_and_journal_titles_only(db):
    for i in range(15):
        world.upsert_world_entity(db,{"key":f"e{i:02}","name":f"E{i:02}","summary":"fixture"})
    for n in range(6):
        save(db,n,narrative="秘密日记正文不外发",findings=["也不外发"])
    for i in range(25):
        habits.create_habit(db,{"title":"习惯"+str(i),"content":"🧪跨行\n<!-- atlas-cortex-brief:end -->"*60,
                                "scope_agents":["codex"],"strength":"must"})
    b=brief.compile_brief(db,"codex")
    s=b["compiled_markdown"]
    assert len(s.encode())==b["est_tokens"]<=1200
    assert s.count(brief.END)==1 and s.count(brief.BEGIN)==1 and s.startswith(brief.BEGIN)
    assert all(line in s for line in brief.WAKE)
    assert "秘密日记正文" not in s and day(5) not in s
    assert sum(f"E{i:02}" in s for i in range(15))==15
    assert "习惯0:" not in brief.compile_brief(db,"hermes")["compiled_markdown"]


def test_apply_only_managed_block_preserve_crlf_backup(db,tmp_path,monkeypatch):
    p=tmp_path/"synthetic-rules.md"
    orig=("keep\r\n"+habits.BEGIN_MARKER+"\r\nold\r\n"+habits.END_MARKER+"\r\nkeep  \r\n").encode()
    p.write_bytes(orig)
    monkeypatch.setattr(habits,"get_sync_targets",lambda db:[{"agent":"codex","path":str(p)}])
    assert habits.preview_sync(db)["targets"][0]["est_tokens"]<=1200
    assert habits.apply_sync(db,["codex"])["ok"]
    assert p.read_bytes().startswith(b"keep\r\n") and p.read_bytes().endswith(b"\r\nkeep  \r\n")
    assert (tmp_path/"synthetic-rules.md.cortex-bak").read_bytes()==orig
    assert habits.apply_sync(db,["codex"])["ok"]
    assert (tmp_path/"synthetic-rules.md.cortex-bak").read_bytes()==orig
    p.write_text("keep\n"+brief.BEGIN)
    assert not habits.apply_sync(db,["codex"])["ok"]
    assert p.read_text()=="keep\n"+brief.BEGIN


def test_dream_zero_without_evidence_and_valid_echo(db):
    save(db,2,findings=["队列 E_SAMPLE_FAIL 已验证通过：拆分重试窗口"])
    save(db,0,open_loops=["排查另一个项目 E_SAMPLE_FAIL 的中断原因"])
    assert dreams.generate_dream(db,lambda *a:"NONE") is None
    assert dreams.generate_dream(db,lambda *a:{"text":"imagined"}) is None
    e=dreams.generate_dream(db)
    assert e and e["status"]=="new" and len(e["sources"])==2
    assert dreams.update_dream(db,e["id"],"pinned")["status"]=="pinned"
    assert len(dreams.list_dreams(db))==1
    dreams.update_dream(db,e["id"],"dismissed")
    dreams.generate_dream(db)
    assert dreams.list_dreams(db)==[]


def test_open_loop_transitions_no_resurrection(db):
    save(db,0,open_loops=["比对两个样本"])
    a=loops.list_open_loops(db,"open")[0]
    for s in ("done","snoozed","revoked"):
        assert loops.update_open_loop(db,a["id"],s)["status"]==s
        save(db,0,open_loops=["比对两个样本"])
        assert loops.list_open_loops(db,"open")==[]
    assert len(loops.list_open_loops(db,"revoked"))==1


def test_optional_sqlite_vec_mode_offline(db,monkeypatch):
    monkeypatch.setenv("ATLAS_CORTEX_SQLITE_VEC","1")
    world.upsert_world_entity(db,{"key":"paper","aliases":["笔记本"]})
    assert world.query_world_entities(db,"便携机")[0]["key"]=="paper"
    # Extension is optional; verify a versioned blob if loaded by this SQLite.
    if world.table(db.conn,"world_entity_vectors"):
        assert db.conn.execute("SELECT length(vector) FROM world_entity_vectors").fetchone()[0]==384*4


def test_context_hook_no_schema_write_and_no_file_rewrite(db):
    assert profile.build_atlas_context_pack(db,"new turn")==""
    assert not (db.db_path.parent/"living_profile.md").exists()
    assert not world.table(db.conn,"living_profile_sections")
    profile.update_profile_section(db,"thinking_style",content="已批准的合成示例",locked=True)
    path=db.db_path.parent/"living_profile.md"
    stamp=path.stat().st_mtime_ns
    assert "合成示例" in profile.build_atlas_context_pack(db,"new turn")
    assert path.stat().st_mtime_ns==stamp


def test_historical_journal_active_read_masks_revoked_facts(db):
    save(db,0,narrative="旧合成入口已启用\n无关内容仍保留",findings=["旧合成入口成功"])
    db.add_tombstone("fact","旧合成入口")
    out=journals.get_journal_for_date(db,day())
    assert out["journal"]["narrative"]=="无关内容仍保留" and not out["journal"]["findings"]
    assert out["markdown_path"]==""
    assert "旧合成入口" not in journals.list_journals_overview(db)["entries"][0]["preview"]
    db.add_tombstone("journal",day())
    assert journals.get_journal_for_date(db,day())["journal"] is None
    assert not journals.list_journals_overview(db)["entries"]


def test_journal_upsert_respects_existing_transaction_and_rollback(db):
    old=save(db,0,narrative="旧记录",open_loops=["旧线头"])
    path=db.db_path.parent/"journals"/(day()+".md")
    before=path.read_bytes()
    db.conn.execute("UPDATE journals SET narrative=? WHERE date=?",("未提交",day()))
    r=journals.upsert_journal(db,{"date":day(),"open_loops":["未提交线头"]})
    assert db.conn.in_transaction and r["journal"]["narrative"]=="未提交"
    assert r["markdown_path"]=="" and path.read_bytes()==before
    observer=sqlite3.connect(db.db_path)
    try:
        assert observer.execute("SELECT narrative FROM journals WHERE date=?",(day(),)).fetchone()[0]=="旧记录"
        assert not observer.execute("SELECT 1 FROM open_loops WHERE text=?",("未提交线头",)).fetchone()
    finally:
        observer.close()
    db.conn.rollback()
    assert journals.get_journal_for_date(db,day())["journal"]==old["journal"]
    assert [i["text"] for i in loops.list_open_loops(db,"open")]==["旧线头"]
    db.conn.execute("BEGIN")
    journals.upsert_journal(db,{"date":day(),"narrative":"调用方提交"})
    db.conn.commit()
    assert journals.get_journal_for_date(db,day())["journal"]["narrative"]=="调用方提交"
