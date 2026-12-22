import { useEffect, useRef, useState } from 'react';
import { ArrowRight, Search } from 'lucide-react';
import {
  LIVE_AGENT_LABEL,
  formatShortTs,
  searchLiveEvents,
  type LiveSearchHit,
} from './cortexApi';

interface CortexSearchModalProps {
  open: boolean;
  onClose: () => void;
  onJumpToSession: (sessionId: string, seq?: number | null) => void;
}

export function CortexSearchModal({ open, onClose, onJumpToSession }: CortexSearchModalProps) {
  const [query, setQuery] = useState('');
  const [hits, setHits] = useState<LiveSearchHit[]>([]);
  const [elapsed, setElapsed] = useState<number | null>(null);
  const [searching, setSearching] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (open) {
      setQuery('');
      setHits([]);
      setElapsed(null);
      setTimeout(() => inputRef.current?.focus(), 20);
    }
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const q = query.trim();
    if (!q) {
      setHits([]);
      setElapsed(null);
      return;
    }
    let cancelled = false;
    const t = setTimeout(() => {
      setSearching(true);
      searchLiveEvents(q, 'all', 30)
        .then((res) => {
          if (cancelled) return;
          setHits(res.hits);
          setElapsed(res.elapsed_ms);
        })
        .catch(() => {
          if (!cancelled) setHits([]);
        })
        .finally(() => {
          if (!cancelled) setSearching(false);
        });
    }, 180);
    return () => {
      cancelled = true;
      clearTimeout(t);
    };
  }, [open, query]);

  if (!open) return null;

  return (
    <div className="atlas-cortex-root">
      <div className="modal-backdrop" onClick={onClose} role="dialog" aria-modal="true" aria-label="跨 Agent 记忆检索">
        <div className="modal-card" onClick={(e) => e.stopPropagation()}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '13px 18px', borderBottom: '1px solid var(--line)' }}>
            <Search size={15} style={{ color: 'var(--brand)' }} />
            <input
              ref={inputRef}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="输入任意中文词、代码、报错或命令，跨双机 6 大真实源毫秒检索…"
              style={{ flex: 1, border: 'none', outline: 'none', background: 'transparent', fontSize: 13.5, color: 'var(--heading)' }}
            />
            {elapsed !== null && (
              <span style={{ fontSize: 11, color: 'var(--brand)', fontFamily: 'var(--font-mono)' }}>{elapsed} ms</span>
            )}
            <span className="kbd-hint">ESC</span>
          </div>
          <div style={{ maxHeight: '64vh', overflowY: 'auto', padding: '10px 16px 16px' }}>
            <div className="rail-group-title" style={{ paddingLeft: 0 }}>
              全文检索命中 ({searching ? '检索中…' : hits.length})
            </div>
            {!query.trim() && (
              <div style={{ padding: '18px 8px', fontSize: 12.5, color: 'var(--fg-3)' }}>
                跨反重力 / Codex / ZCode / Hermes / DSH / 终端实时搜索原话与工具输出。
              </div>
            )}
            {query.trim() && !searching && hits.length === 0 && (
              <div style={{ padding: '18px 8px', fontSize: 12.5, color: 'var(--fg-3)' }}>未命中 “{query}”</div>
            )}
            {hits.map((h) => (
              <button
                key={`${h.session_id}-${h.event_id}`}
                type="button"
                className="nested-session-row"
                onClick={() => {
                  onJumpToSession(h.session_id, h.seq);
                  onClose();
                }}
              >
                <div style={{ minWidth: 0, textAlign: 'left' }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                    <span style={{ fontSize: 11, fontWeight: 650, color: 'var(--brand)', flexShrink: 0 }}>
                      {LIVE_AGENT_LABEL[h.source_agent] ?? h.source_agent}
                    </span>
                    <span style={{ fontWeight: 600, fontSize: 13, color: 'var(--heading)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {h.session_title}
                    </span>
                    <span style={{ fontSize: 11, color: 'var(--fg-3)', flexShrink: 0 }}>
                      {formatShortTs(h.timestamp)}
                    </span>
                  </div>
                  <div style={{ fontSize: 12, color: 'var(--fg-2)', marginTop: 4, lineHeight: 1.45, wordBreak: 'break-word' }}>
                    {h.text_snippet || h.output_snippet || h.tool_name}
                  </div>
                </div>
                <ArrowRight size={13} style={{ color: 'var(--fg-3)', flexShrink: 0 }} />
              </button>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
