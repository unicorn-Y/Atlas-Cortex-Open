import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  ArrowDownUp,
  ArrowUpRight,
  ChevronDown,
  ChevronRight,
  FolderGit2,
  Layers,
  RefreshCw,
} from 'lucide-react';
import {
  LIVE_AGENT_LABEL,
  fetchDailyTimeline,
  type LiveDailyCalendarCell,
  type LiveDailyDayBucket,
  type LiveDailyTimelineResponse,
} from './cortexApi';

interface DailyMemoryViewProps {
  onEnterLiveSession: (sessionId: string) => void;
  onRequestSync: () => Promise<void>;
  syncing: boolean;
  refreshNonce: number;
}

const AGENT_COLOR: Record<string, string> = {
  antigravity: '#9C6A26',
  codex: '#2D6A4F',
  zcode: '#3A5BA0',
  hermes: '#7B4B94',
  dsh: '#B85D3B',
  powershell: '#5A6577',
};

export function DailyMemoryView({
  onEnterLiveSession,
  onRequestSync,
  syncing,
  refreshNonce,
}: DailyMemoryViewProps) {
  const [agentFilter, setAgentFilter] = useState<string>('all');
  const [queryInput, setQueryInput] = useState('');
  const [debouncedQuery, setDebouncedQuery] = useState('');
  const [order, setOrder] = useState<'desc' | 'asc'>('desc');
  const [compactOnly, setCompactOnly] = useState(false);

  const [data, setData] = useState<LiveDailyTimelineResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [hoveredCell, setHoveredCell] = useState<LiveDailyCalendarCell | null>(null);
  const [activeDate, setActiveDate] = useState<string | null>(null);
  const [expandedDays, setExpandedDays] = useState<Record<string, boolean>>({});

  useEffect(() => {
    const t = setTimeout(() => setDebouncedQuery(queryInput.trim()), 200);
    return () => clearTimeout(t);
  }, [queryInput]);

  const loadData = useCallback(async () => {
    setLoading(true);
    try {
      const res = await fetchDailyTimeline({
        agent: agentFilter,
        q: debouncedQuery,
        days: 120,
      });
      setData(res);
    } finally {
      setLoading(false);
    }
  }, [agentFilter, debouncedQuery]);

  useEffect(() => {
    void loadData();
  }, [loadData, refreshNonce]);

  const orderedDays = useMemo<LiveDailyDayBucket[]>(() => {
    if (!data) return [];
    const list = [...data.days];
    return order === 'desc' ? list : list.reverse();
  }, [data, order]);

  // 为每个活跃日编上累计“第 N 天”序号（按时间正序）
  const dayOrdinalMap = useMemo(() => {
    const map: Record<string, number> = {};
    if (!data) return map;
    const asc = [...data.days].reverse();
    asc.forEach((d, idx) => {
      map[d.date] = idx + 1;
    });
    return map;
  }, [data]);

  const maxDailySessions = useMemo(() => {
    if (!data || data.calendar.length === 0) return 1;
    return Math.max(1, ...data.calendar.map((c) => c.sessions));
  }, [data]);

  const jumpToDate = (dateStr: string) => {
    setActiveDate(dateStr);
    const el = document.getElementById(`day-card-${dateStr}`);
    if (el) {
      el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  };

  const toggleDayExpand = (dateStr: string) => {
    setExpandedDays((prev) => ({ ...prev, [dateStr]: !prev[dateStr] }));
  };

  const formatDateTitle = (dateStr: string) => {
    const parts = dateStr.split('-');
    if (parts.length !== 3) return dateStr;
    return `${Number(parts[1])}月${Number(parts[2])}日`;
  };

  return (
    <div className="daily-memory-root">
      {/* 顶部固定控制与每日增长脉冲条 */}
      <div className="daily-top-panel">
        <div className="daily-header-row">
          <div style={{ display: 'flex', alignItems: 'baseline', gap: 12, flexWrap: 'wrap' }}>
            <h1 style={{ margin: 0, fontSize: 18, fontWeight: 700, color: 'var(--heading)' }}>
              每日记忆
            </h1>
            {data && (
              <span style={{ fontSize: 12, color: 'var(--fg-3)' }}>
                已累计 <strong style={{ color: 'var(--heading)' }}>{data.active_days}</strong> 个活跃日 ·{' '}
                <strong style={{ color: 'var(--heading)' }}>{data.total_sessions}</strong> 场跨 Agent 记录
              </span>
            )}
          </div>

          <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => setOrder((o) => (o === 'desc' ? 'asc' : 'desc'))}
              title="切换时间方向"
            >
              <ArrowDownUp size={12} />
              <span>{order === 'desc' ? '最新一天在前' : '从早到今累加'}</span>
            </button>
            <button
              type="button"
              className={`btn btn-sm ${compactOnly ? 'btn-primary' : ''}`}
              onClick={() => setCompactOnly((v) => !v)}
            >
              <Layers size={12} />
              <span>{compactOnly ? '仅看每日摘要' : '展开每日明细'}</span>
            </button>
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => void onRequestSync()}
              disabled={syncing}
            >
              <RefreshCw size={12} />
              <span>{syncing ? '同步中…' : '同步今日'}</span>
            </button>
          </div>
        </div>

        {/* 每日增长脉冲条（按自然日一格一格向右长到今天） */}
        {data && data.calendar.length > 0 && (
          <div className="daily-growth-strip">
            <div className="daily-growth-meta">
              <span>
                {hoveredCell
                  ? `${hoveredCell.date} (${hoveredCell.weekday}) · ${hoveredCell.sessions} 场会话 · ${hoveredCell.turns} 轮 · 累计第 ${hoveredCell.cumulative_sessions} 场`
                  : `近 ${data.calendar.length} 天每日增长脉搏（点击任意柱条定位当天）`}
              </span>
              <span style={{ fontFamily: 'var(--font-mono)', fontSize: 11 }}>
                {data.calendar[0]?.date} → {data.today}
              </span>
            </div>

            <div className="daily-bars-track" role="list" aria-label="每日记忆增长脉搏">
              {data.calendar.map((cell) => {
                const ratio = cell.sessions > 0 ? Math.max(0.18, Math.sqrt(cell.sessions / maxDailySessions)) : 0;
                const isToday = cell.date === data.today;
                const isSelected = activeDate === cell.date;
                const showMonthTick = cell.day_num === 1 || cell.date === data.calendar[0]?.date;
                return (
                  <button
                    key={cell.date}
                    type="button"
                    className={`daily-bar-slot ${cell.sessions > 0 ? 'has-data' : ''} ${isToday ? 'is-today' : ''} ${isSelected ? 'is-selected' : ''}`}
                    onMouseEnter={() => setHoveredCell(cell)}
                    onMouseLeave={() => setHoveredCell(null)}
                    onClick={() => cell.sessions > 0 && jumpToDate(cell.date)}
                    disabled={cell.sessions === 0}
                    title={`${cell.date} ${cell.weekday}：${cell.sessions} 场会话`}
                  >
                    <div className="daily-bar-wrap">
                      <div
                        className="daily-bar-fill"
                        style={{
                          height: cell.sessions > 0 ? `${Math.round(ratio * 100)}%` : '3px',
                        }}
                      />
                    </div>
                    <span className="daily-bar-tick">
                      {isToday ? '今' : showMonthTick ? cell.month : ''}
                    </span>
                  </button>
                );
              })}
            </div>
          </div>
        )}

        {/* 过滤条 */}
        <div className="daily-filter-row">
          <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
            {['all', 'antigravity', 'codex', 'zcode', 'hermes', 'dsh', 'powershell'].map((aid) => (
              <button
                key={aid}
                type="button"
                className={`agent-pill-btn ${agentFilter === aid ? 'is-active' : ''}`}
                onClick={() => setAgentFilter(aid)}
              >
                {aid === 'all' ? '全部' : (LIVE_AGENT_LABEL[aid] ?? aid)}
              </button>
            ))}
          </div>
          <input
            className="text-input"
            style={{ width: 240, maxWidth: '100%' }}
            value={queryInput}
            onChange={(e) => setQueryInput(e.target.value)}
            placeholder="过滤某天做的事或项目名…"
          />
        </div>
      </div>

      {/* 主体：一天一天累加的清晰日卡片流 */}
      <div className="daily-stream-scroll">
        <div className="daily-stream-inner">
          {loading && !data ? (
            <div style={{ padding: 48, textAlign: 'center', color: 'var(--fg-3)' }}>
              正在按天加载真实记忆…
            </div>
          ) : orderedDays.length === 0 ? (
            <div style={{ padding: 48, textAlign: 'center', color: 'var(--fg-3)' }}>
              当前筛选条件下没有记录
            </div>
          ) : (
            orderedDays.map((day) => {
              const isToday = day.date === data?.today;
              const isExpanded = !!expandedDays[day.date];
              const isHighlighted = activeDate === day.date;
              const limit = isExpanded ? day.sessions.length : 6;
              const shownSessions = compactOnly ? [] : day.sessions.slice(0, limit);
              const hiddenCount = compactOnly ? day.sessions.length : Math.max(0, day.sessions.length - limit);

              return (
                <section
                  key={day.date}
                  id={`day-card-${day.date}`}
                  className={`day-card ${isToday ? 'is-today' : ''} ${isHighlighted ? 'is-highlighted' : ''}`}
                >
                  {/* 左侧日期柱 */}
                  <div className="day-date-col">
                    <div className="day-date-main">
                      <span>{formatDateTitle(day.date)}</span>
                      {isToday && <span className="day-today-badge">今天</span>}
                    </div>
                    <div className="day-date-sub">
                      {day.date.slice(0, 4)} · {day.weekday} · 第 {dayOrdinalMap[day.date] ?? 0} 天
                    </div>
                    <div className="day-date-metrics">
                      <span>{day.session_count} 场</span>
                      <span>{day.turn_count} 轮</span>
                      <span>{day.tool_call_count} 工具</span>
                    </div>
                  </div>

                  {/* 右侧当天记忆内容 */}
                  <div className="day-body-col">
                    <div className="day-summary-bar">
                      <div className="day-agent-chips">
                        {Object.entries(day.agent_counts).map(([aid, cnt]) => (
                          <span
                            key={aid}
                            className="day-agent-chip"
                            style={{
                              borderColor: `${AGENT_COLOR[aid] ?? 'var(--brand)'}44`,
                              color: AGENT_COLOR[aid] ?? 'var(--brand)',
                            }}
                          >
                            {LIVE_AGENT_LABEL[aid] ?? aid} ×{cnt}
                          </span>
                        ))}
                      </div>

                      {day.workspaces.length > 0 && (
                        <div className="day-ws-chips">
                          <FolderGit2 size={12} style={{ color: 'var(--fg-3)', flexShrink: 0 }} />
                          {day.workspaces.slice(0, 4).map((ws) => (
                            <span key={ws} className="day-ws-chip">
                              {ws}
                            </span>
                          ))}
                          {day.workspaces.length > 4 && (
                            <span style={{ fontSize: 11, color: 'var(--fg-3)' }}>
                              +{day.workspaces.length - 4}
                            </span>
                          )}
                        </div>
                      )}
                    </div>

                    {shownSessions.length > 0 && (
                      <div className="day-session-rows">
                        {shownSessions.map((s) => (
                          <button
                            key={s.session_id}
                            type="button"
                            className="day-session-row"
                            onClick={() => onEnterLiveSession(s.session_id)}
                          >
                            <span className="day-row-time">{s.time_hm}</span>
                            <span
                              className="day-row-agent"
                              style={{ color: AGENT_COLOR[s.source_agent] ?? 'var(--brand)' }}
                            >
                              {LIVE_AGENT_LABEL[s.source_agent] ?? s.source_agent}
                            </span>
                            <span className="day-row-title" title={s.title}>
                              {s.title}
                            </span>
                            {s.workspace_short && (
                              <span className="day-row-ws">{s.workspace_short}</span>
                            )}
                            <span className="day-row-stat">
                              {s.turn_count}轮 · {s.tool_call_count}工具
                            </span>
                            <ArrowUpRight size={13} className="day-row-arrow" />
                          </button>
                        ))}
                      </div>
                    )}

                    {hiddenCount > 0 && (
                      <button
                        type="button"
                        className="day-expand-btn"
                        onClick={() => {
                          if (compactOnly) {
                            setCompactOnly(false);
                            setExpandedDays((p) => ({ ...p, [day.date]: true }));
                          } else {
                            toggleDayExpand(day.date);
                          }
                        }}
                      >
                        <ChevronRight size={13} />
                        <span>
                          {compactOnly
                            ? `查看当天全部 ${day.session_count} 场记录`
                            : `展开当天其余 ${hiddenCount} 场记录（共 ${day.session_count} 场）`}
                        </span>
                      </button>
                    )}

                    {!compactOnly && isExpanded && day.sessions.length > 6 && (
                      <button
                        type="button"
                        className="day-expand-btn"
                        onClick={() => toggleDayExpand(day.date)}
                      >
                        <ChevronDown size={13} />
                        <span>收起至前 6 场</span>
                      </button>
                    )}
                  </div>
                </section>
              );
            })
          )}
        </div>
      </div>
    </div>
  );
}
