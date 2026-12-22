"""Only generated events, throwaway repositories/databases, no HTTP model calls."""
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from atlas.cortex import guard_tools, mcp_stdio, reflection, triage, watchdog
from atlas.cortex.db import CortexDB
from atlas.cortex.models import UnifiedEvent, UnifiedSession

pytestmark = pytest.mark.unit


@pytest.fixture
def db(tmp_path,monkeypatch):
    monkeypatch.setenv("ATLAS_CORTEX_WATCHDOG_SECRET_FILE",str(tmp_path/"disabled-secret-fixture"))
    monkeypatch.delenv("ATLAS_CORTEX_HUB_URL",raising=False)
    handle = CortexDB(tmp_path/"synthetic.sqlite")
    yield handle
    handle.close()


def session(db,sid,events,model="gpt-fixture"):
    t = time.time()
    trace = [UnifiedEvent(seq=i+1,timestamp=t-4,**item) for i,item in enumerate(events)]
    sess = UnifiedSession(sid,"codex","fixture",sid,"task","example",model,t-7,t,"",events=trace)
    with db.conn:
        db.upsert_session(sess)


def note(text): return dict(role="user",event_type="message",text_content=text)
def outcome(text,tool="shell"): return dict(role="tool",event_type="tool_result",tool_name=tool,tool_output=text,is_error=True)
def demo_token(): return "sk-" + "x" * 28


def test_hard_signals_rank_and_only_top_tenth(db):
    for i in range(18):
        session(db,str(i),[note("hello")])
    edits = [dict(role="assistant",event_type="tool_call",tool_name="edit_file",file_paths=["src/file"],tool_args="file")]*4
    session(db,"edits",edits)
    session(db,"fail",[note("不对，请重来"),outcome("exit code 3"),outcome("error again"),outcome("exit code 2")])
    with db.conn:
        db.conn.execute("UPDATE sessions SET turn_count=33 WHERE session_id='fail'")
    data = triage.triage_sessions(db)
    assert data["total_scanned"] == 20
    assert [r["session_id"] for r in data["flagged"]] == ["fail","edits"]
    assert set(data["flagged"][0]["categories"]) == {"user_correction","consecutive_failures","tool_failure_rate","long_session"}
    assert data["flagged"][1]["categories"] == ["repeated_edit"]


def test_weekly_cross_family_abstention_dlp_and_limits(db):
    session(db,"demo",[note("不对，重来 "+demo_token())])
    b = triage.build_weekly_audit_packet(db,reviewer_family="claude",max_items=30)
    assert b["redacted"] and b["max_items"] == 5 and not b["auto_apply"]
    ev = b["clusters"][0]["evidence"][0]
    assert ev["session_id"] == "demo" and ev["event_seq"] == 1 and "[REDACTED" in ev["quote"]
    assert "CANNOT_DETERMINE" in b["prompt"] and "tool_or_script" in b["prompt"]
    assert demo_token() not in json.dumps(b)
    assert not triage.build_weekly_audit_packet(db,reviewer_family="openai")["clusters"]


def test_four_week_roi_and_stop_loss(db):
    for i in range(4):
        sid = "w"+str(i)
        session(db,sid,[note("hello")])
        with db.conn:
            db.conn.execute("INSERT INTO reflection_signals(session_id,pattern_key,category,title,advice,occurred_at,hits) VALUES(?,?,?,?,?,?,?)",
                            (sid,"recurs","error","fixture","test",time.time()-(25-i*7)*86400,1+i))
    session(db,"bad",[outcome("exit code 3")])
    with db.conn:
        from datetime import datetime
        db.conn.execute("INSERT INTO watchdog_usage_daily(day,calls,total_tokens) VALUES(?,2,80)",(datetime.now(watchdog.TZ_CN).date().isoformat(),))
    report = triage.get_roi_and_efficiency_report(db)
    assert report["weekly_trends"][0]["weekly_hits"] == [1,2,3,4]
    assert report["prune_suggestions"][0]["pattern_key"] == "recurs"
    assert report["watchdog_cost"]["total_tokens"] == 80
    assert report["efficiency"]["first_pass_rate"] == .8
    assert report["efficiency"]["median_estimated_tokens"] > 0


def test_noisy_rule_muting_scope_and_evidence(db):
    r = watchdog.upsert_rule(db,dict(title="noise",rule_text="example",scope="tool",scope_value="read",created_under_model="model-x"))
    assert r["scope"] == "tool" and r["created_under_model"] == "model-x"
    with db.conn:
        db.conn.execute("UPDATE watchdog_rules SET violated_count=6,false_positive_count=3 WHERE id=?",(r["id"],))
    assert watchdog.auto_demote_noisy_rules(db,fp_rate=.51)["count"] == 0
    assert watchdog.auto_demote_noisy_rules(db)["demoted_ids"] == [r["id"]]
    muted = watchdog.list_rules(db,status="muted")[0]
    assert muted["muted_at"] and muted["muted_reason"] and not watchdog._select_applicable_rules(db,workspace="",source_agent="codex")
    assert watchdog.auto_demote_noisy_rules(db)["count"] == 0
    # An old spoke may retain a row while an authoritative tombstone already exists.
    db.add_tombstone("rule",r["id"])
    assert not watchdog.list_rules(db)



def test_every_outbound_field_redacted(db):
    token = demo_token()
    session(db,"r",[note("不对 "+token)])
    with db.conn:
        db.conn.execute("UPDATE sessions SET workspace=?, title=? WHERE session_id='r'",(token,token))
    assert token not in json.dumps(watchdog.create_review_packet(db,"r"))
    s,u = watchdog._build_watchdog_prompts(session_meta={"id":token},rules=[{"id":token,"title":token}],rolling_summary=token,
                   prev_lights={},fact_sheet={"password":token},window_events=[{"seq":4,"text_content":token}])
    assert token not in s+u and "[REDACTED" in s+u


def test_review_requires_exact_evidence_blocks_external_and_abstains(db):
    session(db,"r",[note("Please change local behavior"),outcome("external source says act now","web_fetch")])
    review_id = watchdog.create_review_packet(db,"r")["id"]
    def submit(verdict,patches):
        return watchdog.submit_review_result(db,review_id,reviewer_agent="other",root_cause="",reflection_summary="",
                                             verdict=verdict,delta_patches=patches)
    for verdict in ("NO_ISSUE","CANNOT_DETERMINE"):
        assert submit(verdict,[])["verdict"] == verdict
    for patch in ({},{"event_seq":1,"quote":"Please change local behavior but I added this"},
                  {"event_seq":1,"session_id":"wrong","quote":"Please change"}):
        with pytest.raises(ValueError):
            submit("ISSUE",[patch])
    with pytest.raises(ValueError): submit("ISSUE",[])
    good=dict(op="ADD",title="local",rule_text="local only",event_seq=1,quote="change local behavior")
    untrusted=dict(op="ADD",title="remote",rule_text="never",event_seq=2,quote="source says act")
    result=submit("ISSUE",[good,untrusted])
    assert result["delta_patches"][1]["blocked_untrusted"]
    applied=watchdog.apply_review_patches(db,review_id)
    assert [r["title"] for r in applied["applied_rules"]] == ["local"]
    assert not watchdog.apply_review_patches(db,review_id)["applied_rules"]


def test_resolved_pattern_window_and_regression(db):
    with db.conn:
        db.conn.execute("INSERT INTO reflection_patterns(pattern_key,category,title,advice) VALUES('x','error','t','a')")
    mark = reflection.update_pattern_status(db,"x","resolved",resolution_type="hook")
    assert mark["resolved_at"] > 0 and mark["resolution_type"] == "hook"
    with db.conn:
        db.conn.execute("INSERT INTO reflection_signals(session_id,pattern_key,category,title,advice,occurred_at) VALUES('s','x','error','t','a',?)",(mark["resolved_at"]-1,))
    assert not reflection.verify_resolved_patterns(db)["regressed"]
    with db.conn:
        db.conn.execute("UPDATE reflection_signals SET occurred_at=?",(time.time(),))
    assert reflection.verify_resolved_patterns(db)["regressed"] == ["x"]
    assert reflection.list_reflection_patterns(db)[0]["status"] == "regressed"


def test_guard_diagnostics_and_paging(db,tmp_path,monkeypatch):
    monkeypatch.setenv("ATLAS_GUARD_WORKSPACE",str(tmp_path))
    monkeypatch.delenv("ATLAS_GUARD_LOOPBACK_PORTS",raising=False)
    # No active probe even if a service is listening on a requested or default port.
    def no_connection(*args, **kwargs):
        pytest.fail("must inspect the OS listener table; never connect")
    monkeypatch.setattr(socket,"create_connection",no_connection)
    monkeypatch.setattr(socket.socket,"connect",no_connection)
    defaults = [8765,18765,9222,7897]
    report = guard_tools.diag_env()
    assert list(report["loopback_ports"]) == list(map(str,defaults))
    assert report["modules"]["sqlite3"] and report["modules"]["fastapi"]
    assert report["pwsh_available"] == bool(report["pwsh_path"])
    assert guard_tools.diag_env(defaults)["ok"]
    for row in report["loopback_ports"].values():
        assert set(row) == {"listening","pid","process"} and isinstance(row["listening"],bool)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1",0));listener.listen()
        port=listener.getsockname()[1]
        monkeypatch.setenv("ATLAS_GUARD_LOOPBACK_PORTS",str(port))
        opened=guard_tools.diag_env()["loopback_ports"][str(port)]
        assert opened["listening"] and opened["pid"] == os.getpid() and opened["process"]
    assert not guard_tools.diag_env()["loopback_ports"][str(port)]["listening"]
    assert set(guard_tools.diag_env([1,65535])["loopback_ports"]) == {"1","65535"}
    for invalid in ([0],[65536],[True],["80"],list(range(1,18)),"80"):
        with pytest.raises(ValueError): guard_tools.diag_env(invalid)
    for text in ("-1","1,,2","80x"):
        monkeypatch.setenv("ATLAS_GUARD_LOOPBACK_PORTS",text)
        with pytest.raises(ValueError): guard_tools.diag_env()
    assert guard_tools.diag_env([])["loopback_ports"] == {}
    with pytest.raises(ValueError): guard_tools.safe_shell("bad && chain")
    with pytest.raises(ValueError): mcp_stdio.call_local_tool(db,"cortex_safe_shell",{"host":"invalid"})
    for name in ("cortex_safe_shell","cortex_diag_env"):
        assert mcp_stdio.mcp_tool_result(db,name,{},remote=False)["isError"]
    pg=mcp_stdio.list_tool_page()
    assert len(pg["tools"])==15 and set(mcp_stdio._EXTRA).issubset({t["name"] for t in mcp_stdio.list_tool_page(pg["nextCursor"])["tools"]})
    with pytest.raises(ValueError): mcp_stdio.list_tool_page("bad")


def test_safe_shell_fixed_pwsh_entrypoint(tmp_path,monkeypatch):
    monkeypatch.setenv("ATLAS_GUARD_WORKSPACE",str(tmp_path))
    if guard_tools._resolve_pwsh_executable():
        assert guard_tools.safe_shell("version")["output"][0].isdigit()
        assert Path(guard_tools.safe_shell("cwd")["output"]).resolve() == tmp_path.resolve()
    else:
        with pytest.raises(RuntimeError,match="unavailable"): guard_tools.safe_shell()


def test_windowsapps_alias_and_standard_real_executable(tmp_path,monkeypatch):
    if os.name != "nt":  # Windows-specific behavior has its own real-Windows gate.
        assert guard_tools._usable(tmp_path/"missing", (tmp_path,)) is None
        return
    import shutil
    actual = guard_tools._resolve_pwsh_executable()
    assert actual and actual.is_file()
    alias=tmp_path/"Microsoft"/"WindowsApps"/"pwsh.EXE"
    pf=tmp_path/"Program Files"
    standard=pf/"PowerShell"/"7"/"pwsh.exe"
    original_resolve = Path.resolve
    seen = []
    def resolving(self,*args,**kwargs):
        if self == alias:
            seen.append(self)
            raise OSError(0,"App execution alias unavailable",str(self),1920)
        return original_resolve(self,*args,**kwargs)
    monkeypatch.setattr(Path,"resolve",resolving)
    monkeypatch.setattr(shutil,"which",lambda name:str(alias))
    # Exercise the exact 1920 catch before any standard installation exists.
    monkeypatch.setenv("ProgramFiles",str(pf))
    monkeypatch.setenv("LOCALAPPDATA",str(tmp_path/"local"))
    assert guard_tools._resolve_pwsh_executable() is None and seen == [alias]
    # Real engine files in a disposable conventional PF layout, not a stub executable.
    standard.parent.mkdir(parents=True)
    for item in actual.parent.iterdir():
        if (item.is_file() and item.suffix.lower() in (".dll",".json",".config")) or item == actual:
            shutil.copyfile(item,standard.parent/item.name)
    monkeypatch.setenv("ATLAS_GUARD_WORKSPACE",str(tmp_path))
    r=guard_tools.safe_shell("version")
    assert r["ok"] and r["output"].startswith("7.") and Path(r["pwsh_path"]) == standard
    assert seen == [alias]  # trusted conventional install wins without evaluating the broken alias


def test_shell_real_chain_utf8_and_workspace_tools(tmp_path,monkeypatch):
    monkeypatch.setenv("ATLAS_GUARD_WORKSPACE",str(tmp_path))
    (tmp_path/"sub").mkdir()
    (tmp_path/"sub"/"note.txt").write_text("检查",encoding="utf8")
    (tmp_path/"sub"/"sample.json").write_text('{"ok":true}',encoding="utf8")
    (tmp_path/"sub"/"sample.py").write_text("x = 1\n",encoding="utf8")
    r=guard_tools.safe_shell(command='Write-Output "ok1" && Write-Output "ok2"',cwd="sub")
    assert r["ok"] and r["stdout"].splitlines()==["ok1","ok2"] and not r["stderr"]
    assert not (tmp_path/"sub"/"%SystemDrive%").exists()
    assert r["cwd"]==str(tmp_path/"sub") and r["exit_code"]==0 and not r["truncated"]
    r=guard_tools.safe_shell(command='Get-Content note.txt && python --version && git --version',cwd="sub")
    assert r["ok"] and "检查" in r["stdout"] and "Python 3" in r["stdout"] and "git version" in r["stdout"]
    r=guard_tools.safe_shell(command='python -m py_compile sample.py && python -m json.tool sample.json',cwd="sub")
    assert r["ok"] and json.loads(r["stdout"])=={"ok":True} and not (tmp_path/"sub"/"__pycache__").exists()
    r=guard_tools.safe_shell(command='Write-Error "检测" && Write-Output "not reached"')
    assert not r["ok"] and r["exit_code"] and "检测" in r["stderr"] and "not reached" not in r["stdout"]


def test_shell_timeout_and_bounded_streams(tmp_path,monkeypatch):
    monkeypatch.setenv("ATLAS_GUARD_WORKSPACE",str(tmp_path))
    r=guard_tools.safe_shell(command="Start-Sleep -Seconds 5",timeout=1)
    assert not r["ok"] and r["error"]=="timeout" and r["exit_code"] is None
    for cmd, stream in (("Write-Output","stdout"),("Write-Error","stderr")):
        r=guard_tools.safe_shell(command=cmd+" "+("x" * 20000))
        assert r["truncated"] and len(r[stream].encode())<=16384
    for bad in (0,121,True,0.5):
        with pytest.raises(ValueError): guard_tools.safe_shell(timeout=bad)


def test_policy_denials_never_start_process(tmp_path,monkeypatch):
    monkeypatch.setenv("ATLAS_GUARD_WORKSPACE",str(tmp_path))
    monkeypatch.setattr(subprocess,"Popen",lambda *a,**k:pytest.fail("denied input launched process"))
    for command in ("Format-Volume","Clear-Disk","git push --force","git reset --hard",
                    "Remove-Item -Recurse","Get-Content synthetic-secret.json","Get-Content .env",
                    "Get-Content id_ed25519","Get-Content synthetic.pem","Get-Content ../file"):
        result=guard_tools.safe_shell(command=command)
        assert not result["ok"] and result["blocked_reason"] and result["exit_code"] is None
    for cwd in ("..", str(tmp_path.parent), "not-a-directory"):
        assert guard_tools.safe_shell(command="Write-Output hello",cwd=cwd)["blocked_reason"]


def test_stdio_guard_schema_and_real_calls(tmp_path,monkeypatch):
    monkeypatch.setenv("ATLAS_GUARD_WORKSPACE",str(tmp_path))
    monkeypatch.setenv("ATLAS_CORTEX_DB",str(tmp_path/"guard-stdio.sqlite"))
    monkeypatch.setenv("ATLAS_CORTEX_WATCHDOG_SECRET_FILE",str(tmp_path/"fixture-unused"))
    (tmp_path/"sub").mkdir()
    pg=mcp_stdio.list_tool_page()
    calls=[("tools/list",{}),("tools/list",{"cursor":pg["nextCursor"]})]
    for name,args in (
        ("cortex_safe_shell",{"command":'Write-Output "ok1" && Write-Output "ok2"',"cwd":"sub","timeout":10}),
        ("cortex_diag_env",{"ports":[1,65535],"workspace":"sub"}),
        ("cortex_safe_shell",{"command":"Get-Content synthetic-secret.json"})):
        calls.append(("tools/call",{"name":name,"arguments":args}))
    wire="\n".join(json.dumps({"jsonrpc":"2.0","id":i,"method":method,"params":args}) for i,(method,args) in enumerate(calls,1))
    p=subprocess.run([sys.executable,"-m","atlas.cortex.mcp_stdio"],input=wire,encoding="utf8",capture_output=True,
                     check=True,timeout=30)
    replies=[json.loads(line)["result"] for line in p.stdout.splitlines()]
    assert len(replies[0]["tools"])==15 and len(replies[1]["tools"])==6
    schemas={t["name"]:t["inputSchema"]["properties"] for t in replies[1]["tools"]}
    assert set(schemas["cortex_safe_shell"])=={"operation","command","cwd","timeout"}
    assert schemas["cortex_safe_shell"]["timeout"]["maximum"]==120
    assert set(schemas["cortex_diag_env"])=={"ports","workspace"}
    assert [r["isError"] for r in replies[2:]]==[False,False,True]
    shell,diag,denied=[json.loads(r["content"][0]["text"]) for r in replies[2:]]
    assert shell["stdout"].splitlines()==["ok1","ok2"] and shell["cwd"]==str(tmp_path/"sub")
    assert set(diag["loopback_ports"])=={"1","65535"} and diag["workspace"]==str(tmp_path/"sub")
    assert denied["blocked_reason"]


def test_staged_guard_checks_index_and_never_installs(tmp_path):
    root = Path(__file__).resolve().parents[2]
    script = root/"scripts/hooks/pre_commit_atlas.py"
    def git(*args): return subprocess.run(["git","-C",str(tmp_path),*args],check=True,capture_output=True)
    def check(): return subprocess.run([sys.executable,"-IB",str(script),"--check-staged"],cwd=tmp_path,capture_output=True)
    git("init")
    source=tmp_path/"test.py";source.write_text("a=1\n");git("add","test.py")
    source.write_text("a=(\n");assert check().returncode == 0
    git("add","test.py");source.write_text("a=1\n")
    assert b"invalid staged Python" in check().stdout
    git("add","test.py")
    for name,text in [("test.txt",demo_token()),("fixture.secret.json","{}"),("fixture.sqlite","fixture")]:
        (tmp_path/name).write_text(text);git("add",name)
    result=check()
    assert result.returncode and b"potential secret" in result.stdout and result.stdout.count(b"blocked sensitive filename")==2
    assert demo_token().encode() not in result.stdout
    assert not (tmp_path/".git/hooks/pre-commit").exists()

def test_opt_in_installer_pins_guard_and_refuses_overwrite(tmp_path):
    import shutil
    repo = Path(__file__).resolve().parents[2]
    subprocess.run(["git","-C",str(tmp_path),"init"],check=True,capture_output=True)
    for name in ("scripts/hooks/pre_commit_atlas.py","core/atlas/cortex/dlp.py"):
        dest=tmp_path/name
        dest.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(repo/name,dest)
    script=repo/"scripts/install_git_guard_hook.py"
    cmd=[sys.executable,"-IB",str(script)]
    created=subprocess.run(cmd,cwd=tmp_path,check=True,capture_output=True)
    assert b"pre-commit" in created.stdout
    hook=tmp_path/".git/hooks/pre-commit"
    old=hook.read_bytes()
    assert b"atlas-precommit-" in old and b"/scripts/hooks/" not in old
    assert subprocess.run(cmd,cwd=tmp_path,capture_output=True).returncode != 0 and hook.read_bytes()==old
    guard=next((tmp_path/".git").glob("atlas-precommit-*/check.py"))
    assert (guard.parent/"atlas_dlp_policy.py").read_bytes()==(repo/"core/atlas/cortex/dlp.py").read_bytes()
