import { useCallback, useEffect, useState } from 'react';
import { ChevronDown, ChevronUp, HardDriveDownload, RefreshCw } from 'lucide-react';
import { LIVE_AGENT_LABEL, cortexRequest, type QuietNotice } from './cortexApi';

interface SyncSourceItem {
  source_agent: string;
  last_attempt_at?: number;
  last_success_at?: number;
  last_error?: string;
  consecutive_failures?: number;
  hub_last_push_at?: number;
  hub_last_error?: string;
  pending_push_count?: number;
}

interface SyncRuntimeInfo {
  mode: 'hub' | 'spoke';
  daemon_running: boolean;
  interval_sec: number;
  autostart_configured: boolean;
  autostart_entries: string[];
}

interface SyncHealthPayload {
  items: SyncSourceItem[];
  notices: QuietNotice[];
  runtime?: SyncRuntimeInfo;
  unavailable?: boolean;
}

function stale(item: SyncSourceItem) {
  const age = Date.now() / 1000 - (item.last_success_at || 0);
  return age > 210 || age < -90;
}

function formatAgo(ts?: number): string {
  if (!ts || ts <= 0) return '尚未运行';
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (diff < 15) return '刚刚';
  if (diff < 60) return `${diff}秒前`;
  if (diff < 3600) return `${Math.floor(diff / 60)}分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}小时前`;
  return `${Math.floor(diff / 86400)}天前`;
}

export function useSyncStatus(connected: boolean, refreshNonce: number, apiBaseUrl: string) {
  const [data, setData] = useState<SyncHealthPayload | null>(null);
  const [tick, setTick] = useState(0);

  const load = useCallback(async (signal?: AbortSignal) => {
    if (!connected) return;
    const timer = new AbortController();
    const deadline = setTimeout(() => timer.abort(), 8000);
    const cancel = () => timer.abort();
    signal?.addEventListener('abort', cancel);
    try {
      const res = await cortexRequest<SyncHealthPayload>('/sync/health', 'GET', undefined, timer.signal);
      if (!Array.isArray(res.items) || !res.runtime) throw new Error('状态不完整');
      if (!signal?.aborted) setData(res);
    } catch {
      if (!signal?.aborted) setData({ items: [], notices: [], unavailable: true });
    } finally {
      clearTimeout(deadline);
      signal?.removeEventListener('abort', cancel);
    }
  }, [connected]);

  useEffect(() => {
    setData(null);
  }, [connected, apiBaseUrl]);

  useEffect(() => {
    if (!connected) return;
    const c = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      await load(c.signal);
      if (!c.signal.aborted) timer = setTimeout(poll, 30000);
    };
    void poll();
    return () => {
      c.abort();
      clearTimeout(timer);
    };
  }, [connected, apiBaseUrl, refreshNonce, tick, load]);

  return { data, reload: () => setTick((n) => n + 1) };
}

export function SyncStatusTrigger({
  data,
  open,
  onToggle,
}: {
  data: SyncHealthPayload | null;
  open: boolean;
  onToggle: () => void;
}) {
  if (!data) return null;
  const items = data.items || [];
  const notices = data.notices || [];
  const sources = items.filter((x) => x.source_agent !== 'hub');
  const hub = items.find((x) => x.source_agent === 'hub');
  const latestTs = Math.max(0, ...sources.map((s) => s.last_success_at || 0));
  const pending = hub?.pending_push_count || 0;

  let summary = '后台同步 · 就绪';
  let tone = 'is-ok';
  if (data.unavailable) {
    summary = '同步状态不可用';
    tone = 'is-warn';
  } else if (data.runtime?.mode === 'hub' && !data.runtime.daemon_running) {
    summary = '后台同步已停止';
    tone = 'is-warn';
  } else if (notices.length > 0 || sources.some(s => s.last_error) || hub?.hub_last_error) {
    summary = notices.length ? `同步异常 (${notices.length})` : '同步异常';
    tone = 'is-warn';
  } else if (!sources.length || sources.some(stale)) {
    summary = '采集状态过期';
    tone = 'is-warn';
  } else if (pending > 0) {
    summary = `后台同步 · 待推送 ${pending}`;
    tone = 'is-warn';
  } else if (latestTs > 0) {
    summary = `本机采集正常 · ${formatAgo(latestTs)}`;
  }

  return (
    <button
      type="button"
      className={`cortex-status-pill ${tone}`}
      aria-expanded={open}
      onClick={onToggle}
      title="查看后台同步、自启与备份状态"
    >
      <span>{summary}</span>
      {open ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
    </button>
  );
}

export function SyncStatusDrawer({
  data,
  open,
  onNotify,
  onRefresh,
}: {
  data: SyncHealthPayload | null;
  open: boolean;
  onNotify: (msg: string) => void;
  onRefresh: () => void;
}) {
  const [busy, setBusy] = useState<'sync' | 'backup' | ''>('');
  if (!open || !data) return null;
  if (data.unavailable) return (
    <section className="cortex-status-drawer" role="status">
      无法读取同步状态，请检查 Atlas 服务。系统会自动重试。
      <button type="button" onClick={onRefresh}>立即重试</button>
    </section>
  );

  const rt = data.runtime;
  const items = data.items || [];
  const sources = items.filter((x) => x.source_agent !== 'hub');
  const hub = items.find((x) => x.source_agent === 'hub');

  async function runRetry() {
    setBusy('sync');
    try {
      await cortexRequest('/sync/retry', 'POST', {});
      onNotify('已完成一轮增量同步');
      onRefresh();
    } catch (e) {
      onNotify(e instanceof Error ? e.message : '同步失败');
    } finally {
      setBusy('');
    }
  }

  async function runBackup() {
    setBusy('backup');
    try {
      const res = await cortexRequest<{ archive_name?: string; size_bytes?: number }>('/backup', 'POST', {});
      const mb = res.size_bytes ? `${(res.size_bytes / 1048576).toFixed(1)} MB` : '';
      onNotify(`冷备份已完成：${res.archive_name || '已归档'}${mb ? ` (${mb})` : ''}`);
    } catch (e) {
      onNotify(e instanceof Error ? e.message : '冷备份失败');
    } finally {
      setBusy('');
    }
  }

  return (
    <section className="cortex-status-drawer" aria-label="记忆同步与服务状态">
      <div className="cortex-status-meta">
        <span>
          <strong>运行角色</strong>：{rt?.mode === 'spoke' ? '分机单向推送' : '主脑常驻'}（每 {rt?.interval_sec || 60} 秒）
        </span>
        <span>
          <strong>后台同步</strong>：{rt?.daemon_running ? '运行中' : rt?.mode === 'hub' ? '已停止' : '外部独立进程/按需'}
        </span>
        <span>
          <strong>开机自启</strong>：
          {rt?.autostart_configured ? `已启用 (${rt.autostart_entries.join(', ')})` : '未检测到自启项'}
        </span>
        {hub && (
          <span>
            <strong>主脑推送</strong>：{formatAgo(hub.hub_last_push_at)} · 待补推 {hub.pending_push_count || 0}
            {hub.hub_last_error ? ` · ${hub.hub_last_error}` : ''}
          </span>
        )}
        <div className="cortex-status-ops">
          <button type="button" disabled={!!busy} onClick={() => void runRetry()}>
            <RefreshCw size={12} /> {busy === 'sync' ? '同步中…' : '立即增量同步'}
          </button>
          <button type="button" disabled={!!busy} onClick={() => void runBackup()}>
            <HardDriveDownload size={12} /> {busy === 'backup' ? '备份中…' : '立即冷备份'}
          </button>
        </div>
      </div>

      {sources.length > 0 && (
        <div className="cortex-status-grid">
          {sources.map((s) => {
            const hasErr = Boolean(s.last_error) || stale(s);
            return (
              <div key={s.source_agent} className={`cortex-status-cell ${hasErr ? 'is-err' : ''}`}>
                <span className="cortex-status-agent">{LIVE_AGENT_LABEL[s.source_agent] || s.source_agent}</span>
                <span className="cortex-status-time">{formatAgo(s.last_success_at || s.last_attempt_at)}</span>
                <span className="cortex-status-state">{s.last_error ? `异常：${s.last_error}` : stale(s) ? '状态过期' : '正常'}</span>
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
