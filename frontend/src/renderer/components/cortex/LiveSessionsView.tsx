import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Brain,
  ChevronDown,
  ChevronRight,
  FileCode2,
  FolderOpen,
  PanelRightClose,
  PanelRightOpen,
  RefreshCw,
  ShieldAlert,
  Terminal,
  Wrench,
} from 'lucide-react';
import {
  LIVE_AGENT_LABEL,
  fetchLiveSessionDetail,
  fetchLiveSessions,
  formatShortTs,
  formatUnixTs,
  type LiveAgentStat,
  type LiveEvent,
  type LiveSessionDetail,
  type LiveSessionSummary,
} from './cortexApi';

const PAGE = 200;
const LIST_PAGE = 120;

interface LiveSessionsViewProps {
  agentStats: LiveAgentStat[];
  selectedSessionId: string;
  highlightedSeq: number | null;
  onSelectSession: (sessionId: string, seq?: number | null) => void;
  onRequestSync: () => Promise<void>;
  syncing: boolean;
  refreshNonce: number;
}

export function LiveSessionsView({
  agentStats,
  selectedSessionId,
  highlightedSeq,
  onSelectSession,
  onRequestSync,
  syncing,
  refreshNonce,
}: LiveSessionsViewProps) {
  const [agentFilter, setAgentFilter] = useState<string>('all');
  const [searchInput, setSearchInput] = useState('');
  const [debouncedQuery, setDebouncedQuery] = useState('');

  const [sessions, setSessions] = useState<LiveSessionSummary[]>([]);
  const [totalSessions, setTotalSessions] = useState(0);
  const [loadingList, setLoadingList] = useState(false);
  const [listOffset, setListOffset] = useState(0);
  const [page, setPage] = useState<{ id: string; seq: number | null; offset: number } | null>(null);
  const pageOffset = page?.id === selectedSessionId && page.seq === highlightedSeq ? page.offset : null;
  const [showSystem, setShowSystem] = useState(false);
  useEffect(() => setListOffset(0), [agentFilter, debouncedQuery]);
  useEffect(() => setPage(null), [selectedSessionId, highlightedSeq]);

  const [detail, setDetail] = useState<LiveSessionDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);

  const [showInspector, setShowInspector] = useState(true);
  const [showReasoning, setShowReasoning] = useState(false);
  const [showTools, setShowTools] = useState(true);
  const [expandedIds, setExpandedIds] = useState<Record<number, boolean>>({});

  useEffect(() => {
    const t = setTimeout(() => setDebouncedQuery(searchInput.trim()), 220);
    return () => clearTimeout(t);
  }, [searchInput]);

  const loadList = useCallback(async (signal: AbortSignal) => {
    setLoadingList(true);
    try {
      const res = await fetchLiveSessions({
        agent: agentFilter,
        q: debouncedQuery,
        limit: LIST_PAGE, offset: listOffset,
      });
      if (signal.aborted) return;
      setSessions(res.items);
      setTotalSessions(res.total);
      if (res.items.length > 0) {
        const exists = res.items.some((s) => s.session_id === selectedSessionId);
        if (!selectedSessionId || (!exists && !selectedSessionId.includes(':'))) {
          onSelectSession(res.items[0].session_id, null);
        }
      }
    } finally {
      if (!signal.aborted) setLoadingList(false);
    }
  }, [agentFilter, debouncedQuery, listOffset, onSelectSession, selectedSessionId]);

  useEffect(() => {
    const controller = new AbortController();
    void loadList(controller.signal);
    return () => controller.abort();
  }, [loadList, refreshNonce]);

  useEffect(() => {
    if (!selectedSessionId || !selectedSessionId.includes(':')) return;
    let cancelled = false;
    setLoadingDetail(true);
    setDetail((current) => current?.session_id === selectedSessionId ? current : null);
    const anchor = pageOffset === null ? highlightedSeq : null;
    fetchLiveSessionDetail(selectedSessionId, PAGE, pageOffset ?? 0, anchor)
      .then((d) => {
        if (cancelled) return;
        setDetail(d);
        if (anchor != null) {
          setShowSystem(d.events.some((e) => e.seq === anchor && e.role === 'system'));
          setShowReasoning(true);
          setShowTools(true);
          setTimeout(() => {
            document.getElementById(`live-ev-${anchor}`)?.scrollIntoView({
              behavior: 'smooth',
              block: 'center',
            });
          }, 80);
        }
      })
      .catch(() => {
        if (!cancelled) setDetail(null);
      })
      .finally(() => {
        if (!cancelled) setLoadingDetail(false);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedSessionId, highlightedSeq, refreshNonce, pageOffset]);

  const visibleEvents = useMemo(() => {
    if (!detail) return [];
    return detail.events.filter((ev) => {
      if (ev.role === 'system' && !showSystem) return false;
      if (ev.event_type === 'reasoning' && !showReasoning) return false;
      if (
        (ev.event_type === 'tool_call' ||
          ev.event_type === 'tool_result' ||
          ev.event_type === 'command' ||
          ev.event_type === 'file_change') &&
        !showTools
      ) {
        return false;
      }
      return true;
    });
  }, [detail, showReasoning, showTools, showSystem]);

  const touchedFiles = useMemo(() => {
    if (!detail) return [];
    const set = new Set<string>();
    for (const ev of detail.events) {
      for (const fp of ev.file_paths) {
        if (fp) set.add(fp);
      }
    }
    return Array.from(set);
  }, [detail]);

  const totalAcrossAgents = useMemo(
    () => agentStats.reduce((sum, a) => sum + a.sessions, 0),
    [agentStats],
  );

  const toggleExpand = (id: number) =>
    setExpandedIds((prev) => ({ ...prev, [id]: !prev[id] }));

  return (
    <div className={`split-workspace sessions-three-col ${showInspector ? '' : 'no-inspector'}`}>
      {/* 左栏：真实跨 Agent 会话目录 */}
      <aside className="session-list-pane" aria-label="真实会话目录">
        <div className="agent-filter-strip">
          <button
            type="button"
            className={`agent-pill-btn ${agentFilter === 'all' ? 'is-active' : ''}`}
            onClick={() => setAgentFilter('all')}
          >
            全部 ({totalAcrossAgents})
          </button>
          {['antigravity', 'codex', 'zcode', 'hermes', 'dsh', 'powershell'].map((aid) => {
            const stat = agentStats.find((a) => a.source_agent === aid);
            return (
              <button
                key={aid}
                type="button"
                className={`agent-pill-btn ${agentFilter === aid ? 'is-active' : ''}`}
                onClick={() => setAgentFilter(aid)}
              >
                {LIVE_AGENT_LABEL[aid] ?? aid} {stat ? `(${stat.sessions})` : '(0)'}
              </button>
            );
          })}
        </div>

        <div
          style={{
            padding: '10px 12px',
            borderBottom: '1px solid var(--line)',
            display: 'flex',
            gap: 8,
            alignItems: 'center',
          }}
        >
          <input
            className="text-input"
            style={{ flex: 1 }}
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
            placeholder="全文检索标题、工作区或原话…"
          />
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => void onRequestSync()}
            disabled={syncing}
            title="增量拉取本机最新会话"
          >
            <RefreshCw size={12} className={syncing ? 'spin-icon' : ''} />
          </button>
        </div>

        <div
          style={{
            padding: '6px 12px',
            fontSize: 11,
            color: 'var(--fg-3)',
            borderBottom: '1px solid var(--line)',
            display: 'flex',
            justifyContent: 'space-between',
          }}
        >
          <span>{loadingList ? '查询中…' : `共 ${totalSessions} 场`}</span>
          {totalSessions > LIST_PAGE && (
            <span>
              <button type="button" disabled={loadingList || !listOffset} onClick={() => setListOffset(Math.max(0, listOffset - LIST_PAGE))}>上一页</button>
              <button type="button" disabled={loadingList || listOffset + sessions.length >= totalSessions} onClick={() => setListOffset(listOffset + LIST_PAGE)}>下一页</button>
            </span>
          )}
        </div>

        <div key={listOffset} className="pane-scroll" style={{ flex: 1 }}>
          {sessions.map((s) => {
            const isActive = detail?.session_id === s.session_id || selectedSessionId === s.session_id;
            return (
              <button
                key={s.session_id}
                type="button"
                className={`session-list-item ${isActive ? 'is-active' : ''}`}
                onClick={() => onSelectSession(s.session_id, null)}
              >
                <div
                  style={{
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'center',
                    gap: 6,
                    fontSize: 11,
                    color: 'var(--fg-3)',
                  }}
                >
                  <span style={{ color: 'var(--brand)', fontWeight: 600 }}>
                    {LIVE_AGENT_LABEL[s.source_agent] ?? s.source_agent}
                  </span>
                  <span>{formatShortTs(s.updated_at)}</span>
                </div>
                <div
                  style={{
                    fontSize: 12.8,
                    fontWeight: 600,
                    color: 'var(--heading)',
                    marginTop: 4,
                    lineHeight: 1.38,
                    display: '-webkit-box',
                    WebkitLineClamp: 2,
                    WebkitBoxOrient: 'vertical',
                    overflow: 'hidden',
                    textAlign: 'left',
                  }}
                >
                  {s.title}
                </div>
                <div
                  style={{
                    display: 'flex',
                    gap: 8,
                    marginTop: 5,
                    fontSize: 11,
                    color: 'var(--fg-3)',
                    flexWrap: 'wrap',
                  }}
                >
                  <span>{s.turn_count} 轮</span>
                  <span>{s.tool_call_count} 工具</span>
                  {s.redacted_count > 0 && (
                    <span style={{ color: 'var(--brand)' }}>脱敏 {s.redacted_count}</span>
                  )}
                </div>
              </button>
            );
          })}
          {!loadingList && sessions.length === 0 && (
            <div style={{ padding: 24, textAlign: 'center', color: 'var(--fg-3)', fontSize: 12.5 }}>
              没有匹配的会话记录
            </div>
          )}
        </div>
      </aside>

      {/* 中栏：真实完整现场还原器 */}
      <main className="session-chat-pane">
        {loadingDetail && !detail ? (
          <div style={{ padding: 48, textAlign: 'center', color: 'var(--fg-3)' }}>正在加载完整现场…</div>
        ) : !detail ? (
          <div style={{ padding: 48, textAlign: 'center', color: 'var(--fg-3)' }}>
            请从左侧选择一场真实会话
          </div>
        ) : (
          <>
            <header className="session-chat-header">
              <div style={{ minWidth: 0 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  <span className="pill-brand">{LIVE_AGENT_LABEL[detail.source_agent] ?? detail.source_agent}</span>
                  <h2
                    style={{
                      margin: 0,
                      fontSize: 15.5,
                      color: 'var(--heading)',
                      fontWeight: 650,
                      overflow: 'hidden',
                      textOverflow: 'ellipsis',
                      whiteSpace: 'nowrap',
                    }}
                    title={detail.title}
                  >
                    {detail.title}
                  </h2>
                </div>
                <div
                  style={{
                    fontSize: 11.5,
                    color: 'var(--fg-3)',
                    marginTop: 4,
                    display: 'flex',
                    gap: 10,
                    flexWrap: 'wrap',
                  }}
                >
                  <span>{formatUnixTs(detail.started_at)} → {formatShortTs(detail.updated_at)}</span>
                  {detail.model && <span>模型：{detail.model}</span>}
                  <span>{detail.turn_count} 轮 · {detail.event_count} 事件</span>
                </div>
              </div>

              <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexShrink: 0 }}>
                <button
                  type="button"
                  className={`btn btn-sm ${showTools ? 'btn-primary' : ''}`}
                  onClick={() => setShowTools((v) => !v)}
                >
                  <Wrench size={12} />
                  <span>工具轨迹</span>
                </button>
                <button
                  type="button"
                  className={`btn btn-sm ${showReasoning ? 'btn-primary' : ''}`}
                  onClick={() => setShowReasoning((v) => !v)}
                >
                  <Brain size={12} />
                  <span>思考过程</span>
                </button>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => setShowInspector((v) => !v)}
                  title={showInspector ? '收起右栏' : '展开右栏'}
                >
                  {showInspector ? <PanelRightClose size={13} /> : <PanelRightOpen size={13} />}
                </button>
              </div>
            </header>

            <nav aria-label="会话记录翻页" style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 6, padding: '6px 16px', fontSize: 12 }}>
              {detail.event_count > PAGE && (
                <>
                  <button type="button" className="btn btn-sm" disabled={loadingDetail || !detail.offset}
                    onClick={() => setPage({ id: selectedSessionId, seq: highlightedSeq, offset: Math.max(0, detail.offset - PAGE) })}>上一段</button>
                  <span>{detail.offset + 1}–{detail.offset + detail.events.length} / {detail.event_count}</span>
                  <button type="button" className="btn btn-sm" disabled={loadingDetail || !detail.has_more}
                    onClick={() => setPage({ id: selectedSessionId, seq: highlightedSeq, offset: detail.offset + detail.events.length })}>下一段</button>
                  <button type="button" className="btn btn-sm" disabled={loadingDetail || !detail.has_more}
                    onClick={() => setPage({ id: selectedSessionId, seq: highlightedSeq, offset: detail.event_count - PAGE })}>最新</button>
                </>
              )}
              {detail.events.some((ev) => ev.role === 'system') && (
                <button type="button" className="btn btn-sm" aria-pressed={showSystem} onClick={() => setShowSystem(!showSystem)}>
                  {showSystem ? '隐藏系统通知' : '显示系统通知'}
                </button>
              )}
            </nav>
            <div key={detail.session_id + ':' + detail.offset} className="pane-scroll" style={{ flex: 1, padding: '18px 24px 48px' }}>
              <div style={{ maxWidth: 860, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: 12 }}>
                {!visibleEvents.length && <span>这一段的记录已隐藏，可在上方打开对应类型。</span>}
                {visibleEvents.map((ev) => (
                  <LiveEventBlock
                    key={ev.id}
                    ev={ev}
                    isHighlighted={highlightedSeq === ev.seq}
                    expanded={!!expandedIds[ev.id]}
                    onToggle={() => toggleExpand(ev.id)}
                  />
                ))}
              </div>
            </div>
          </>
        )}
      </main>

      {/* 右栏：真实会话元信息与文件轨迹 */}
      {showInspector && (
        <aside className="session-inspector-pane" aria-label="会话元数据">
          {detail ? (
            <div className="pane-scroll" style={{ padding: '16px 16px 32px', display: 'flex', flexDirection: 'column', gap: 16 }}>
              <div>
                <div className="rail-group-title" style={{ paddingLeft: 0 }}>会话档案</div>
                <div style={{ fontSize: 12, color: 'var(--fg-2)', display: 'flex', flexDirection: 'column', gap: 6 }}>
                  <div><strong>设备：</strong>{detail.device_id}</div>
                  <div><strong>来源：</strong>{LIVE_AGENT_LABEL[detail.source_agent] ?? detail.source_agent}</div>
                  {detail.model && <div><strong>模型：</strong>{detail.model}</div>}
                  <div><strong>对话轮次：</strong>{detail.turn_count}</div>
                  <div><strong>工具/命令数：</strong>{detail.tool_call_count}</div>
                  {(detail.tokens_in > 0 || detail.tokens_out > 0) && (
                    <div>
                      <strong>Tokens：</strong>
                      {detail.tokens_in.toLocaleString()} 入 / {detail.tokens_out.toLocaleString()} 出
                    </div>
                  )}
                </div>
              </div>

              {detail.workspace && (
                <div>
                  <div className="rail-group-title" style={{ paddingLeft: 0 }}>工作区</div>
                  <div
                    style={{
                      fontSize: 11.5,
                      color: 'var(--fg-2)',
                      wordBreak: 'break-all',
                      display: 'flex',
                      gap: 6,
                      alignItems: 'flex-start',
                    }}
                  >
                    <FolderOpen size={13} style={{ flexShrink: 0, marginTop: 2, color: 'var(--brand)' }} />
                    <span>{detail.workspace}</span>
                  </div>
                </div>
              )}

              {detail.redacted_count > 0 && (
                <div
                  style={{
                    padding: '10px 12px',
                    borderRadius: 8,
                    border: '1px solid var(--line)',
                    background: 'var(--surface-2)',
                    fontSize: 12,
                    color: 'var(--fg-2)',
                    display: 'flex',
                    gap: 8,
                    alignItems: 'center',
                  }}
                >
                  <ShieldAlert size={14} style={{ color: 'var(--brand)', flexShrink: 0 }} />
                  <span>入库时已自动脱敏拦截 {detail.redacted_count} 处敏感凭据</span>
                </div>
              )}

              {touchedFiles.length > 0 && (
                <div>
                  <div className="rail-group-title" style={{ paddingLeft: 0 }}>
                    涉及文件 ({touchedFiles.length})
                  </div>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 5 }}>
                    {touchedFiles.slice(0, 25).map((fp) => (
                      <div
                        key={fp}
                        style={{
                          fontSize: 11.5,
                          color: 'var(--fg-2)',
                          wordBreak: 'break-all',
                          fontFamily: 'var(--font-mono)',
                          padding: '4px 6px',
                          borderRadius: 5,
                          background: 'var(--surface-2)',
                        }}
                      >
                        {fp}
                      </div>
                    ))}
                  </div>
                </div>
              )}

              <div>
                <div className="rail-group-title" style={{ paddingLeft: 0 }}>本地原始出处</div>
                <div
                  style={{
                    fontSize: 11,
                    color: 'var(--fg-3)',
                    wordBreak: 'break-all',
                    fontFamily: 'var(--font-mono)',
                  }}
                >
                  {detail.source_path}
                </div>
              </div>
            </div>
          ) : null}
        </aside>
      )}
    </div>
  );
}

function LiveEventBlock({
  ev,
  isHighlighted,
  expanded,
  onToggle,
}: {
  ev: LiveEvent;
  isHighlighted: boolean;
  expanded: boolean;
  onToggle: () => void;
}) {
  const highlightStyle = isHighlighted
    ? { outline: '2px solid var(--brand)', outlineOffset: 3, borderRadius: 10 }
    : undefined;

  // 折叠型：思考过程 / 工具调用 / 命令执行 / 文件变更
  if (
    ev.event_type === 'reasoning' ||
    ev.event_type === 'tool_call' ||
    ev.event_type === 'tool_result' ||
    ev.event_type === 'command' ||
    ev.event_type === 'file_change'
  ) {
    const isReasoning = ev.event_type === 'reasoning';
    const isFile = ev.event_type === 'file_change';
    const isCmd = ev.event_type === 'command';
    const label = isReasoning
      ? '思考过程'
      : isFile
        ? `文件变更 · ${ev.file_paths[0] ?? ev.tool_name}`
        : isCmd
          ? `终端命令 · ${(ev.tool_args || ev.text_content).slice(0, 72)}`
          : `工具调用 · ${ev.tool_name || ev.event_type}`;

    return (
      <div
        id={`live-ev-${ev.seq}`}
        style={{
          border: `1px solid ${ev.is_error ? '#c95343' : 'var(--line)'}`,
          borderRadius: 8,
          background: 'var(--surface-2)',
          overflow: 'hidden',
          ...highlightStyle,
        }}
      >
        <button
          type="button"
          onClick={onToggle}
          style={{
            width: '100%',
            display: 'flex',
            alignItems: 'center',
            gap: 8,
            padding: '7px 12px',
            border: 'none',
            background: 'transparent',
            color: 'var(--fg-2)',
            cursor: 'pointer',
            fontSize: 12,
            textAlign: 'left',
          }}
        >
          {expanded ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
          {isReasoning ? (
            <Brain size={13} style={{ color: 'var(--fg-3)' }} />
          ) : isFile ? (
            <FileCode2 size={13} style={{ color: 'var(--brand)' }} />
          ) : (
            <Terminal size={13} style={{ color: ev.is_error ? '#c95343' : 'var(--brand)' }} />
          )}
          <span
            style={{
              flex: 1,
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
              fontFamily: isReasoning ? 'inherit' : 'var(--font-mono)',
            }}
          >
            {label}
          </span>
          {ev.is_error && <span style={{ color: '#c95343', fontSize: 11, fontWeight: 600 }}>ERROR</span>}
          <span style={{ fontSize: 11, color: 'var(--fg-3)' }}>{formatShortTs(ev.timestamp)}</span>
        </button>

        {expanded && (
          <div
            style={{
              padding: '10px 14px 12px',
              borderTop: '1px solid var(--line)',
              display: 'flex',
              flexDirection: 'column',
              gap: 8,
              fontSize: 12,
            }}
          >
            {ev.text_content && (
              <pre
                style={{
                  margin: 0,
                  whiteSpace: 'pre-wrap',
                  wordBreak: 'break-word',
                  fontFamily: isReasoning ? 'inherit' : 'var(--font-mono)',
                  color: 'var(--fg-2)',
                  lineHeight: 1.55,
                }}
              >
                {ev.text_content}
              </pre>
            )}
            {ev.tool_args && ev.tool_args !== ev.text_content && (
              <div>
                <div style={{ fontSize: 11, color: 'var(--fg-3)', marginBottom: 4 }}>入参 / 命令</div>
                <pre
                  style={{
                    margin: 0,
                    padding: '8px 10px',
                    borderRadius: 6,
                    background: 'var(--bg)',
                    whiteSpace: 'pre-wrap',
                    wordBreak: 'break-word',
                    fontFamily: 'var(--font-mono)',
                    fontSize: 11.5,
                    color: 'var(--fg-1)',
                  }}
                >
                  {ev.tool_args}
                </pre>
              </div>
            )}
            {ev.tool_output && (
              <div>
                <div style={{ fontSize: 11, color: 'var(--fg-3)', marginBottom: 4 }}>输出</div>
                <pre
                  style={{
                    margin: 0,
                    padding: '8px 10px',
                    borderRadius: 6,
                    background: 'var(--bg)',
                    whiteSpace: 'pre-wrap',
                    wordBreak: 'break-word',
                    fontFamily: 'var(--font-mono)',
                    fontSize: 11.5,
                    color: 'var(--fg-2)',
                    maxHeight: 360,
                    overflowY: 'auto',
                  }}
                >
                  {ev.tool_output}
                </pre>
              </div>
            )}
          </div>
        )}
      </div>
    );
  }

  // 主对话消息（用户 / 助手）
  const isUser = ev.role === 'user';
  return (
    <article
      id={`live-ev-${ev.seq}`}
      style={{
        padding: isUser ? '12px 16px' : '14px 18px',
        borderRadius: 10,
        border: `1px solid ${isUser ? 'var(--brand-soft, var(--line))' : 'var(--line)'}`,
        background: isUser ? 'var(--surface-2)' : 'var(--surface-1)',
        ...highlightStyle,
      }}
    >
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          marginBottom: 8,
          fontSize: 11.5,
          color: 'var(--fg-3)',
        }}
      >
        <span style={{ fontWeight: 650, color: isUser ? 'var(--brand)' : 'var(--heading)' }}>
          {ev.role === 'system' ? '系统通知' : ev.role === 'agent' ? '代理指派' : isUser ? '你' : ev.model ? `助手 · ${ev.model}` : '助手'}
        </span>
        <span>
          #{ev.seq} · {formatShortTs(ev.timestamp)}
        </span>
      </div>
      <div
        style={{
          fontSize: 13.5,
          lineHeight: 1.68,
          color: 'var(--fg-1)',
          wordBreak: 'break-word',
        }}
      >
        <SafeMarkdown text={ev.text_content} />
      </div>
    </article>
  );
}

function renderInline(text: string) {
  const tokens = text.split(/(`[^`]+`|\*\*[^*]+\*\*)/g);
  return tokens.map((tok, idx) => {
    if (tok.startsWith('`') && tok.endsWith('`') && tok.length >= 2) {
      return (
        <code
          key={idx}
          style={{
            fontFamily: 'var(--font-mono)',
            fontSize: '0.88em',
            padding: '1px 5px',
            borderRadius: 4,
            background: 'var(--surface-2)',
            border: '1px solid var(--line)',
          }}
        >
          {tok.slice(1, -1)}
        </code>
      );
    }
    if (tok.startsWith('**') && tok.endsWith('**') && tok.length >= 4) {
      return <strong key={idx}>{tok.slice(2, -2)}</strong>;
    }
    return <span key={idx}>{tok}</span>;
  });
}

function SafeMarkdown({ text }: { text: string }) {
  const blocks = text.split(/(```[\s\S]*?```)/g);
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
      {blocks.map((block, bIdx) => {
        if (block.startsWith('```') && block.endsWith('```')) {
          const inner = block.slice(3, -3).replace(/^[a-zA-Z0-9_-]+\n/, '');
          return (
            <pre
              key={bIdx}
              style={{
                margin: '4px 0',
                padding: '10px 12px',
                borderRadius: 8,
                background: 'var(--surface-2)',
                border: '1px solid var(--line)',
                fontFamily: 'var(--font-mono)',
                fontSize: 12,
                overflowX: 'auto',
                whiteSpace: 'pre-wrap',
                wordBreak: 'break-word',
              }}
            >
              {inner}
            </pre>
          );
        }
        const lines = block.split('\n');
        return (
          <div key={bIdx} style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
            {lines.map((line, lIdx) => {
              const trimmed = line.trim();
              if (!trimmed) return <div key={lIdx} style={{ height: 4 }} />;
              if (trimmed === '---' || trimmed === '***') {
                return <hr key={lIdx} style={{ border: 'none', borderTop: '1px solid var(--line)', margin: '6px 0' }} />;
              }
              const hMatch = trimmed.match(/^(#{1,4})\s+(.*)$/);
              if (hMatch) {
                const lvl = hMatch[1].length;
                return (
                  <div
                    key={lIdx}
                    style={{
                      fontWeight: 700,
                      color: 'var(--heading)',
                      fontSize: lvl === 1 ? 16 : lvl === 2 ? 15 : 14,
                      marginTop: 6,
                    }}
                  >
                    {renderInline(hMatch[2])}
                  </div>
                );
              }
              if (trimmed.startsWith('> ')) {
                return (
                  <blockquote
                    key={lIdx}
                    style={{
                      margin: '2px 0',
                      paddingLeft: 10,
                      borderLeft: '2px solid var(--brand)',
                      color: 'var(--fg-2)',
                    }}
                  >
                    {renderInline(trimmed.slice(2))}
                  </blockquote>
                );
              }
              return <div key={lIdx}>{renderInline(line)}</div>;
            })}
          </div>
        );
      })}
    </div>
  );
}
