import { useCallback, useEffect, useState } from 'react';
import {
  Archive,
  Compass,
  GitBranch,
  BookOpenCheck,
  BookText,
  CalendarDays,
  MessageSquareText,
  RefreshCw,
  Search,
  SlidersHorizontal,
} from 'lucide-react';
import { t } from '../services/i18n';
import MemlibBrowser from '../components/memory/MemlibBrowser';
import {
  fetchLiveHealth,
  setCortexApiBase,
  triggerLiveSync,
  type LiveHealthResponse,
} from '../components/cortex/cortexApi';
import { ExperienceView, type ExperienceState } from '../components/cortex/ExperienceView';
import { ProjectLinesView } from '../components/cortex/ProjectLinesView';
import { JournalView } from '../components/cortex/JournalView';
import { DailyMemoryView } from '../components/cortex/DailyMemoryView';
import { LiveSessionsView } from '../components/cortex/LiveSessionsView';
import { HabitsView } from '../components/cortex/HabitsView';
import { CortexSearchModal } from '../components/cortex/CortexSearchModal';
import { WorldStateView } from '../components/cortex/WorldStateView';
import { QuietNoticeBar } from '../components/cortex/QuietNoticeBar';
import { SyncStatusDrawer, SyncStatusTrigger, useSyncStatus } from '../components/cortex/SyncStatusPanel';
import '../components/cortex/cortex.css';

type CortexTab = 'projects' | 'experience' | 'journal' | 'daily' | 'sessions' | 'habits' | 'legacy' | 'world';

export default function MemoryPage({
  apiBaseUrl,
  connected,
  onToast,
}: {
  apiBaseUrl: string;
  connected: boolean;
  onToast: (text: string) => void;
}) {
  setCortexApiBase(apiBaseUrl);

  const [tab, setTab] = useState<CortexTab>('projects');
  const [experience, setExperience] = useState<ExperienceState>({
    query: '', search: '', selected: '', drafts: {},
  });
  const [projectQuery, setProjectQuery] = useState('');
  const [projectId, setProjectId] = useState('');
  const [health, setHealth] = useState<LiveHealthResponse | null>(null);
  const [syncing, setSyncing] = useState(false);
  const [refreshNonce, setRefreshNonce] = useState(0);
  const [statusOpen, setStatusOpen] = useState(false);
  const syncStatus = useSyncStatus(connected, refreshNonce, apiBaseUrl);
  const [selectedSessionId, setSelectedSessionId] = useState('');
  const [highlightedSeq, setHighlightedSeq] = useState<number | null>(null);
  const [searchOpen, setSearchOpen] = useState(false);

  const loadHealth = useCallback(async () => {
    if (!connected) return;
    setCortexApiBase(apiBaseUrl);
    const h = await fetchLiveHealth();
    setHealth(h);
  }, [apiBaseUrl, connected]);

  useEffect(() => {
    void loadHealth();
  }, [loadHealth, refreshNonce]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setSearchOpen((v) => !v);
      } else if (e.key === 'Escape') {
        setSearchOpen(false);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  const handleSync = useCallback(async () => {
    setSyncing(true);
    try {
      const next = await triggerLiveSync(45, 120);
      if (next) {
        setHealth(next);
        setRefreshNonce((n) => n + 1);
        onToast(`增量同步完成：${next.totals.sessions} 场会话 · ${next.totals.events.toLocaleString()} 条轨迹`);
      }
    } catch {
      onToast('增量同步失败，请检查后端连接');
    } finally {
      setSyncing(false);
    }
  }, [onToast]);

  const handleEnterSession = useCallback((sessionId: string, seq?: number | null) => {
    setSelectedSessionId(sessionId);
    setHighlightedSeq(seq ?? null);
    setTab('sessions');
  }, []);

  return (
    <div className="screen page">
      <div className="atlas-cortex-root flex min-h-0 flex-1 flex-col overflow-hidden">
        <header className="cortex-atlas-topbar">
          <div className="cortex-atlas-brand">
            <h1 className="cortex-atlas-title">{t('记忆')}</h1>
            <nav className="cortex-atlas-tabs" aria-label="记忆分区">
              <button type="button" className={tab === 'projects' ? 'is-active' : ''} onClick={() => setTab('projects')}>
                <GitBranch size={13} />
                <span>项目主线</span>
              </button>
              <button type="button" className={tab === 'experience' ? 'is-active' : ''} onClick={() => setTab('experience')}>
                <BookOpenCheck size={13} />
                <span>经验库{Object.keys(experience.drafts).length ? ' · 未保存' : ''}</span>
              </button>
              <button
                type="button"
                className={tab === 'journal' ? 'is-active' : ''}
                onClick={() => setTab('journal')}
              >
                <BookText size={13} />
                <span>记忆日记</span>
              </button>
              <button
                type="button"
                className={tab === 'daily' ? 'is-active' : ''}
                onClick={() => setTab('daily')}
              >
                <CalendarDays size={13} />
                <span>每日流水</span>
              </button>
              <button
                type="button"
                className={tab === 'sessions' ? 'is-active' : ''}
                onClick={() => setTab('sessions')}
              >
                <MessageSquareText size={13} />
                <span>完整会话{health ? ` (${health.totals.sessions})` : ''}</span>
              </button>
              <button
                type="button"
                className={tab === 'world' ? 'is-active' : ''}
                onClick={() => setTab('world')}
              >
                <Compass size={13} />
                <span>现实档案</span>
              </button>
              <button
                type="button"
                className={tab === 'habits' ? 'is-active' : ''}
                onClick={() => setTab('habits')}
              >
                <SlidersHorizontal size={13} />
                <span>我的习惯</span>
              </button>
              <button
                type="button"
                className={tab === 'legacy' ? 'is-active' : ''}
                onClick={() => setTab('legacy')}
              >
                <Archive size={13} />
                <span>旧版档案</span>
              </button>
            </nav>
          </div>

          <div className="cortex-atlas-actions">
            {health && (
              <span className="cortex-atlas-stat">
                {health.totals.sessions} 场 · {health.totals.events.toLocaleString()} 条 · 脱敏 {health.totals.redactions}
              </span>
            )}
            {connected && (
              <SyncStatusTrigger
                data={syncStatus.data}
                open={statusOpen}
                onToggle={() => setStatusOpen((v) => !v)}
              />
            )}
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => setSearchOpen(true)}
              aria-label="搜索全部记忆"
            >
              <Search size={13} />
              <span>全局检索</span>
              <span className="kbd-hint">Ctrl K</span>
            </button>
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => void handleSync()}
              disabled={syncing || !connected}
            >
              <RefreshCw size={12} />
              <span>{syncing ? '同步中…' : '同步'}</span>
            </button>
          </div>
        </header>
        {connected && (
          <SyncStatusDrawer
            data={syncStatus.data}
            open={statusOpen}
            onNotify={onToast}
            onRefresh={() => {
              syncStatus.reload();
              setRefreshNonce((n) => n + 1);
            }}
          />
        )}
        {connected && <QuietNoticeBar key={apiBaseUrl} base={apiBaseUrl} refreshNonce={refreshNonce} onNotify={onToast} />}

        {!connected ? (
          <div style={{ padding: 48, textAlign: 'center', color: 'var(--fg-3)', fontSize: 13.5 }}>
            记忆服务未连接
          </div>
        ) : (
          <div className="cortex-atlas-body">
            {tab === 'world' && <WorldStateView onNotify={onToast} />}
            {tab === 'projects' && (
              <ProjectLinesView query={projectQuery} onQuery={setProjectQuery}
                selected={projectId} onSelect={setProjectId} onOpen={handleEnterSession}
                refreshNonce={refreshNonce} onNotify={onToast} />
            )}
            {tab === 'experience' && (
              <ExperienceView state={experience} setState={setExperience}
                refreshNonce={refreshNonce} onOpen={handleEnterSession} onNotify={onToast} />
            )}
            {tab === 'journal' && (
              <JournalView
                onEnterLiveSession={(sid) => handleEnterSession(sid, null)}
                onOpenDailyRaw={() => setTab('daily')}
                onNotify={onToast}
                refreshNonce={refreshNonce}
              />
            )}
            {tab === 'daily' && (
              <DailyMemoryView
                onEnterLiveSession={(sid) => handleEnterSession(sid, null)}
                onRequestSync={handleSync}
                syncing={syncing}
                refreshNonce={refreshNonce}
              />
            )}
            {tab === 'sessions' && (
              <LiveSessionsView
                agentStats={health?.by_agent ?? []}
                selectedSessionId={selectedSessionId}
                highlightedSeq={highlightedSeq}
                onSelectSession={(sid, seq) => {
                  setSelectedSessionId(sid);
                  setHighlightedSeq(seq ?? null);
                }}
                onRequestSync={handleSync}
                syncing={syncing}
                refreshNonce={refreshNonce}
              />
            )}
            {tab === 'habits' && (
              <HabitsView
                onEnterLiveSession={(sid) => handleEnterSession(sid, null)}
                onNotify={onToast}
              />
            )}
            {tab === 'legacy' && (
              <div className="page-inner flex min-h-0 flex-1 flex-col overflow-auto p-4">
                <MemlibBrowser apiBaseUrl={apiBaseUrl} connected={connected} onToast={onToast} />
              </div>
            )}
          </div>
        )}
      </div>

      <CortexSearchModal
        open={searchOpen}
        onClose={() => setSearchOpen(false)}
        onJumpToSession={handleEnterSession}
      />
    </div>
  );
}
