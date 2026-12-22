"""Windows per-user Cortex supervisor. No Atlas imports, transcript access or database writes."""
import argparse
import ctypes
import http.client
import json
import logging
import logging.handlers
import msvcrt
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess as sp
import time
from contextlib import closing

import psutil

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'data' / 'cortex'
DIR = DATA / 'guard'
HIDDEN = sp.CREATE_NO_WINDOW
LOG = logging.getLogger('cortex.guard')
SCRIPTS = {'web':'start_atlas_web.cmd','tunnel':'start_hub_tunnel.cmd','collector':'start_host_sync_daemon.cmd'}
CHECK = 30
ALERT = 180
STALE = 210
SOURCE_NAMES = {'codex','antigravity','zcode','hermes','dsh','powershell'}


def read_state(path):
    try:
        return json.loads(path.read_text('utf-8'))
    except (OSError, ValueError):
        return {}


def save(path, value):
    tmp = path.with_suffix('.part')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), 'utf-8')
    os.replace(tmp, path)


def notify(message):
    """Silent only. No shell UI, notifications, audio or focus changes."""
    LOG.warning('silent status %s',message)
    save(DIR/'last-alert.json',dict(at=time.time(),message=message))
    return True


def transition(state, issues, pending, now, send):
    # Count continuously observed failures, not service uptime. Keep incidents across guard restarts.
    old = state.get('issues', [])
    if issues != old:
        LOG.info('health %s -> %s pending=%s',old,issues,pending)
    state['issues'] = issues
    if issues:
        since = min(now, state.setdefault('since', now))
        state['since'] = since
        state['peak'] = max(state.get('peak',0),pending or 0)
        if now-since >= ALERT and not state.get('alerted'):
            state['alerted'] = send('同步异常已持续 %d 分钟。%s。待推送 %s 场。' %
                                   ((now-since)//60,'，'.join(issues),pending if pending is not None else '未知'))
    elif 'since' in state:
        if state.get('alerted'):
            msg = '同步已恢复，异常持续 %d 分钟。' % (max(0,now-state['since'])//60)
            if pending is not None:
                msg += '积压峰值 %d 场，当前待推送 %d 场。' % (state.get('peak',0),pending)
            if not send(msg):
                return
        for key in ('alerted','since','peak'):
            state.pop(key,None)


def service_health(port):
    with closing(http.client.HTTPConnection('127.0.0.1',port,timeout=6)) as conn:
        conn.request('GET','/api/cortex/sync/health')
        res = conn.getresponse()
        if res.status != 200:
            raise ValueError('HTTP '+str(res.status))
        data = json.loads(res.read(262144))
        if not data.get('ok') or data['runtime']['mode'] != 'hub':
            raise ValueError('unexpected service')
        return data


def accepting(port):
    try:
        with socket.create_connection(('127.0.0.1',port),1):
            return True
    except OSError:
        return False


def db_health(path):
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(x) for x in db.execute('SELECT * FROM sync_health')]
        pending = db.execute('SELECT count(*) FROM cortex_outbox').fetchone()[0]
        return rows, pending


def stale_sources(rows, now):
    good = {r['source_agent'] for r in rows if r['last_success_at'] and
            -90 <= now-r['last_success_at'] <= STALE and r.get('consecutive_failures',0)<2}
    return sorted(SOURCE_NAMES-good)


def processes():
    found = {}
    for p in psutil.process_iter(['name','cmdline','create_time'], ad_value=None):
        cmd = p.info['cmdline'] or []
        name = (p.info['name'] or '').lower()
        if not cmd:
            continue
        if name == 'cmd.exe' and str(DATA).lower() in ' '.join(cmd).lower():
            for key, script in SCRIPTS.items():
                if script in ' '.join(cmd).lower():
                    found[key+'_wrapper'] = p
        if name not in ('python.exe','pythonw.exe') or '-m' not in cmd:
            continue
        if 'atlas.cortex.sync_daemon' in cmd:
            found['collector'] = p
        if 'atlas.cli' in cmd and 'web' in cmd and '8765' in cmd:
            found['web'] = p
    return found


def launch(key, state, now):
    attempts = state.setdefault('attempts',{})
    recent = [x for x in attempts.get(key,[]) if 0 <= now-x < 900]
    if len(recent)>=3 or (recent and now-recent[-1] < 100):
        return
    attempts[key] = recent+[now]
    script = DATA / SCRIPTS[key]
    if not script.is_file():
        raise FileNotFoundError(script)
    if key == 'web':
        # Original startup overwrites its logs. Preserve evidence for the last 5 launches.
        for stream in ('stderr','stdout'):
            path = DATA / ('atlas_web_'+stream+'.log')
            if path.exists():
                shutil.copy2(path,DIR/(path.name+'.'+str(int(now))))
                for old in sorted(DIR.glob(path.name+'.*'))[:-5]:
                    old.unlink()
    proc = sp.Popen([os.environ['COMSPEC'],'/d','/c',str(script)],cwd=ROOT,creationflags=HIDDEN,
                    stdin=sp.DEVNULL,stdout=sp.DEVNULL,stderr=sp.DEVNULL)
    state.setdefault('launches',{})[key] = state.get('launches',{}).get(key,0)+1
    LOG.warning('restart %s wrapper_pid=%s attempts_15min=%s total=%s',key,proc.pid,len(recent)+1,state['launches'][key])
    return proc


def desktop_status():
    # Configure an authenticated SSH host explicitly before enabling peer checks.
    host = os.environ.get('CORTEX_GUARD_SSH_HOST')
    if not host or host.startswith('-'):
        raise ConnectionError('peer SSH host not configured')
    ssh = Path('C:/Program Files/Git/usr/bin/ssh.exe')
    p = sp.run([str(ssh) if ssh.exists() else 'ssh.exe','-o','BatchMode=yes','-o','ConnectTimeout=5',
                '-o','StrictHostKeyChecking=yes',host,r'cmd.exe /d /c type D:\Atlas\data\cortex\guard\pulse.json'],
               timeout=9,creationflags=HIDDEN,capture_output=True)
    if p.returncode:
        raise ConnectionError('no peer pulse')
    peer = json.loads(p.stdout.decode('utf-8-sig'))
    if peer.get('role') != 'desktop' or abs(time.time()-peer['at'])>130:
        raise ValueError('stale peer pulse')
    return peer


class Guard:
    def __init__(self, role):
        self.role = role
        self.state = read_state(DIR/'state.json')
        self.handles = {}
        self.children = {}
        self.peer = None
        self.next_peer = 0
        self.birth = time.time()

    def track(self, procs):
        # Keep an OS handle so we can read an exit code even after process removal.
        kernel = ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        for key,(pid,h) in list(self.handles.items()):
            result = ctypes.c_ulong()
            if kernel.GetExitCodeProcess(h,ctypes.byref(result)) and result.value != 259:
                LOG.warning('exit %s pid=%s code=0x%08x',key,pid,result.value)
                kernel.CloseHandle(h)
                self.handles.pop(key)
        for key,p in procs.items():
            if key not in self.handles:
                handle = kernel.OpenProcess(0x1000,False,p.pid)
                if handle:
                    self.handles[key] = (p.pid,ctypes.c_void_p(handle))
                    LOG.info('observed %s pid=%s',key,p.pid)
        for key,p in list(self.children.items()):
            if p.poll() is not None:
                LOG.warning('wrapper exit %s code=%s',key,p.returncode)
                self.children.pop(key)

    def inspect(self, now):
        hub = self.role=='hub'
        issues = []
        p = processes()
        self.track(p)
        pending = None
        port = 8765 if hub else 18765
        for key in (['web'] if hub else ['collector','tunnel']):
            if key in p or key+'_wrapper' in p or key in self.children:
                continue
            if key != 'collector' and accepting(port):
                continue
            issues.append({'collector':'台式机采集进程停止','web':'主脑服务停止','tunnel':'隧道进程停止'}[key])
            if now-self.birth >= 15:
                child = launch(key,self.state,now)
                if child:
                    self.children[key] = child
        try:
            health = service_health(port)
            if not health['runtime']['daemon_running']:
                issues.append('主脑同步线程停止')
            stale = stale_sources(health['items'],now)
            if stale:
                issues.append('主脑采集延迟 '+','.join(stale))
        except Exception as exc:
            LOG.warning('health port %s %s',port,type(exc).__name__)
            issues.append('主脑接口无响应' if hub else '台式机无法连接主脑')
        if not hub:
            rows,pending = db_health(DATA/'cortex.sqlite')
            stale = stale_sources(rows,now)
            if stale:
                issues.append('台式机采集延迟 '+','.join(stale))
            # A moving queue is normal. Only a failed or stalled transfer merits an alarm.
            ack = next((r for r in rows if r['source_agent']=='hub'),{})
            if pending and (ack.get('hub_last_error') or now-ack.get('hub_last_push_at',0)>120
                            or self.state.get('alerted')):
                issues.append('台式机等待补传')
        else:
            if now>=self.next_peer:
                try:
                    self.peer = desktop_status()
                except Exception as exc:
                    self.peer = None
                    LOG.warning('desktop probe %s',type(exc).__name__)
                self.next_peer = now+60
            if self.peer is None:
                issues.append('台式机离线或状态过期')
            else:
                pending = self.peer.get('pending')
                if not self.peer['ok']:
                    issues.append('台式机同步异常')
        return issues,pending

    def tick(self):
        now = time.time()
        try:
            issues,pending = self.inspect(now)
        except Exception:
            LOG.exception('check failed')
            issues,pending = ['守护检查失败'],None
        transition(self.state,issues,pending,now,notify)
        save(DIR/'state.json',self.state)
        save(DIR/'pulse.json',dict(role=self.role,at=now,ok=not issues,pending=pending,
                                    pid=os.getpid(),issues=issues))


def main(role):
    DIR.mkdir(parents=True,exist_ok=True)
    with open(DIR/'guard.lock','a+b') as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            return
        handler = logging.handlers.RotatingFileHandler(DIR/'guard.log',maxBytes=2_000_000,backupCount=4,encoding='utf-8')
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        LOG.setLevel(logging.INFO)
        LOG.addHandler(handler)
        LOG.info('guard started pid=%s role=%s',os.getpid(),role)
        guard = Guard(role)
        next_check = last = 0
        while True:
            now = time.time()
            if last and (now-last>5 or now<last):
                LOG.info('resume or clock jump %.1fs',now-last)
                next_check = guard.next_peer = 0
            if now >= next_check:
                next_check = now+CHECK
                try:
                    guard.tick()
                except Exception:
                    LOG.exception('state update failed')
            last = time.time()
            time.sleep(1)


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('role',choices=['hub','desktop'])
    main(parser.parse_args().role)

