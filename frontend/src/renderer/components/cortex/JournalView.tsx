import { useCallback, useEffect, useState } from 'react';
import {
  ArrowUpRight,
  BookOpenCheck,
  CalendarDays,
  Check,
  Edit3,
  FileText,
  Save,
  Sparkles,
  X,
} from 'lucide-react';
import {
  LIVE_AGENT_LABEL,
  cortexRequest, type MemoryItem,
  fetchJournalDetail,
  fetchJournalsOverview,
  generateJournalApi,
  saveJournal,
  type LiveJournalDetailResponse,
  type LiveJournalsOverview,
} from './cortexApi';

interface JournalViewProps {
  onEnterLiveSession: (sessionId: string) => void;
  onOpenDailyRaw: () => void;
  onNotify: (msg: string) => void;
  refreshNonce: number;
}

const LLM_CFG_STORAGE_KEY = 'atlas_cortex_journal_llm_cfg_v1';

export function JournalView({
  onEnterLiveSession,
  onOpenDailyRaw,
  onNotify,
  refreshNonce,
}: JournalViewProps) {
  const [overview, setOverview] = useState<LiveJournalsOverview | null>(null);
  const [selectedDate, setSelectedDate] = useState<string>('');
  const [detail, setDetail] = useState<LiveJournalDetailResponse | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);

  const [editing, setEditing] = useState(false);
  const [readMode, setReadMode] = useState<'standard' | 'detailed'>('standard');
  const [draftTitle, setDraftTitle] = useState('');
  const [draftNarrative, setDraftNarrative] = useState('');
  const [draftDetailed, setDraftDetailed] = useState('');
  const [draftDecisions, setDraftDecisions] = useState('');
  const [draftFindings, setDraftFindings] = useState('');
  const [draftLoops, setDraftLoops] = useState('');
  const [draftNotes, setDraftNotes] = useState('');
  const [saving, setSaving] = useState(false);

  // LLM 自动提纯弹窗
  const [genOpen, setGenOpen] = useState(false);
  const [llmBaseUrl, setLlmBaseUrl] = useState('');
  const [llmModel, setLlmModel] = useState('');
  const [llmKey, setLlmKey] = useState('');
  const [generating, setGenerating] = useState(false);
  const [genError, setGenError] = useState('');

  useEffect(() => {
    try {
      const saved = localStorage.getItem(LLM_CFG_STORAGE_KEY);
      if (saved) {
        const parsed = JSON.parse(saved);
        setLlmBaseUrl(parsed.base_url || '');
        setLlmModel(parsed.model || '');
      }
    } catch {
      // ignore
    }
  }, []);

  const loadOverview = useCallback(async () => {
    const res = await fetchJournalsOverview(120);
    setOverview(res);
    setSelectedDate((prev) => {
      if (prev && res.entries.some((e) => e.date === prev)) return prev;
      return res.entries[0]?.date || res.today;
    });
  }, []);

  useEffect(() => {
    void loadOverview();
  }, [loadOverview, refreshNonce]);

  const loadDetail = useCallback(async (dateStr: string) => {
    if (!dateStr) return;
    setLoadingDetail(true);
    setEditing(false);
    try {
      const d = await fetchJournalDetail(dateStr);
      setDetail(d);
    } finally {
      setLoadingDetail(false);
    }
  }, []);

  useEffect(() => {
    if (selectedDate) void loadDetail(selectedDate);
  }, [selectedDate, loadDetail]);

  const startEdit = () => {
    const j = detail?.journal;
    setDraftTitle(j?.title || `${selectedDate} 记忆日记`);
    setDraftNarrative(j?.narrative || '');
    setDraftDetailed(j?.detailed_narrative || '');
    setDraftDecisions((j?.decisions || []).join('\n'));
    setDraftFindings((j?.findings || []).join('\n'));
    setDraftLoops((j?.open_loops || []).join('\n'));
    setDraftNotes(j?.user_notes || '');
    setEditing(true);
  };

  const handleSave = async () => {
    if (!selectedDate) return;
    setSaving(true);
    try {
      const splitLines = (s: string) =>
        s
          .split('\n')
          .map((x) => x.trim())
          .filter(Boolean);
      await saveJournal(selectedDate, {
        title: draftTitle.trim() || `${selectedDate} 记忆日记`,
        narrative: draftNarrative.trim(),
        detailed_narrative: draftDetailed.trim(),
        decisions: splitLines(draftDecisions),
        findings: splitLines(draftFindings),
        open_loops: splitLines(draftLoops),
        user_notes: draftNotes.trim(),
        model_used: detail?.journal?.model_used || 'manual',
        citations: detail?.journal?.citations,
        status: detail?.journal?.status || 'draft',
      });
      await Promise.all([loadOverview(), loadDetail(selectedDate)]);
      setEditing(false);
      onNotify(`已保存 ${selectedDate} 日记并同步落盘 Markdown`);
    } catch (e) {
      onNotify(`保存失败：${e instanceof Error ? e.message : '未知错误'}`);
    } finally {
      setSaving(false);
    }
  };

  const handleQuickSaveNotes = async (nextNotes: string) => {
    if (!selectedDate || !detail?.journal) return;
    setSaving(true);
    try {
      await saveJournal(selectedDate, {
        ...detail.journal,
        user_notes: nextNotes,
      });
      await loadDetail(selectedDate);
      onNotify('个人补充已保存');
    } finally {
      setSaving(false);
    }
  };

  const handleGenerate = async () => {
    if (!selectedDate) return;
    setGenError('');
    setGenerating(true);
    try {
      try {
        localStorage.setItem(
          LLM_CFG_STORAGE_KEY,
          JSON.stringify({ base_url: llmBaseUrl.trim(), model: llmModel.trim() }),
        );
      } catch {
        // ignore
      }
      await generateJournalApi(selectedDate, {
        base_url: llmBaseUrl.trim(),
        api_key: llmKey.trim(),
        model: llmModel.trim(),
      });
      await Promise.all([loadOverview(), loadDetail(selectedDate)]);
      setGenOpen(false);
      onNotify(`已自动提纯生成 ${selectedDate} 记忆日记`);
    } catch (e) {
      setGenError(e instanceof Error ? e.message : '生成失败');
    } finally {
      setGenerating(false);
    }
  };

  const journal = detail?.journal;
  const activity = detail?.day_activity;

  return (
    <div className="journal-workspace">
      {/* 左栏：一天一天累加的日记目录 */}
      <aside className="journal-list-pane" aria-label="按天日记目录">
        <div className="journal-list-head">
          <div>
            <div style={{ fontSize: 14, fontWeight: 700, color: 'var(--heading)' }}>记忆日记</div>
            <div style={{ fontSize: 11.5, color: 'var(--fg-3)', marginTop: 2 }}>
              已提纯 {overview?.journal_count ?? 0} 篇 · 共 {overview?.active_days ?? 0} 个活跃日
            </div>
          </div>
          <button type="button" className="btn btn-sm" onClick={onOpenDailyRaw} title="切换到按天原始记录">
            <CalendarDays size={12} />
            <span>原始流水</span>
          </button>
        </div>

        <div className="pane-scroll" style={{ flex: 1 }}>
          {(overview?.entries || []).map((entry) => {
            const isActive = entry.date === selectedDate;
            return (
              <button
                key={entry.date}
                type="button"
                className={`journal-day-item ${isActive ? 'is-active' : ''}`}
                onClick={() => setSelectedDate(entry.date)}
              >
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
                  <span style={{ fontWeight: 700, fontSize: 13, color: 'var(--heading)', fontFamily: 'var(--font-mono)' }}>
                    {entry.date}
                    {entry.weekday ? ` ${entry.weekday}` : ''}
                  </span>
                  <span
                    className={`journal-status-dot ${entry.has_journal ? 'is-ready' : ''}`}
                    title={entry.has_journal ? '已生成提纯日记' : '待提纯'}
                  >
                    {entry.has_journal ? '已写日记' : `${entry.session_count}场待整理`}
                  </span>
                </div>
                {entry.has_journal ? (
                  <div className="journal-item-title">{entry.title}</div>
                ) : (
                  <div className="journal-item-meta">
                    {entry.agents.map((a) => LIVE_AGENT_LABEL[a] ?? a).join(' · ')}
                  </div>
                )}
              </button>
            );
          })}
        </div>
      </aside>

      {/* 右侧主体：整洁、耐读、有出处可穿透的日记正文 */}
      <main className="journal-reader-pane">
        <JournalSignals revision={refreshNonce} onNotify={onNotify}/>
        <header className="journal-reader-header">
          <div style={{ minWidth: 0, display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <span className="pill-brand">{selectedDate || '—'}</span>
            {activity?.weekday && <span style={{ fontSize: 12, color: 'var(--fg-3)' }}>{activity.weekday}</span>}
            {journal && !editing && (
              <div className="journal-mode-toggle" role="tablist" aria-label="日记详略切换">
                <button
                  type="button"
                  role="tab"
                  aria-selected={readMode === 'standard'}
                  className={readMode === 'standard' ? 'is-active' : ''}
                  onClick={() => setReadMode('standard')}
                >
                  精读日记 ({(journal.narrative || '').length.toLocaleString()}字)
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={readMode === 'detailed'}
                  className={readMode === 'detailed' ? 'is-active' : ''}
                  onClick={() => setReadMode('detailed')}
                >
                  详尽实录
                  {journal.detailed_narrative
                    ? ` (${journal.detailed_narrative.length.toLocaleString()}字)`
                    : ' (未生成)'}
                </button>
              </div>
            )}
          </div>

          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
            {!editing ? (
              <>
                {journal?.status === 'draft' && (
                  <button type="button" className="btn btn-sm" disabled={saving} onClick={async () => {
                    setSaving(true);
                    try {
                      await saveJournal(journal.date, { status: 'verified' });
                      await loadDetail(journal.date);
                      onNotify('已标记为本人核对');
                    } catch {
                      onNotify('核对状态保存失败');
                    } finally {
                      setSaving(false);
                    }
                  }}>我已核对</button>
                )}
                <button type="button" className="btn btn-sm" onClick={startEdit}>
                  <Edit3 size={12} />
                  <span>{journal ? '编辑 / 补充' : '手写今天日记'}</span>
                </button>
                <button type="button" className="btn btn-primary btn-sm" onClick={() => setGenOpen(true)}>
                  <Sparkles size={12} />
                  <span>{journal ? '重新用模型提纯' : '模型自动提纯这天'}</span>
                </button>
              </>
            ) : (
              <>
                <button type="button" className="btn btn-sm" onClick={() => setEditing(false)}>
                  <X size={12} />
                  <span>取消</span>
                </button>
                <button
                  type="button"
                  className="btn btn-primary btn-sm"
                  onClick={() => void handleSave()}
                  disabled={saving}
                >
                  <Save size={12} />
                  <span>{saving ? '保存中…' : '保存并写入 Markdown'}</span>
                </button>
              </>
            )}
          </div>
        </header>

        <div className="pane-scroll" style={{ flex: 1, padding: '24px 32px 64px' }}>
          <div style={{ maxWidth: 840, margin: '0 auto' }}>
            {loadingDetail ? (
              <div style={{ padding: 48, textAlign: 'center', color: 'var(--fg-3)' }}>加载中…</div>
            ) : editing ? (
              <div className="journal-editor-form">
                <label className="form-field">
                  <span>当日主题</span>
                  <input
                    className="text-input"
                    value={draftTitle}
                    onChange={(e) => setDraftTitle(e.target.value)}
                  />
                </label>

                <label className="form-field">
                  <span>精读日记正文（支持 ### 小节标题、**加粗**、`代码`）</span>
                  <textarea
                    className="text-input"
                    rows={9}
                    value={draftNarrative}
                    onChange={(e) => setDraftNarrative(e.target.value)}
                  />
                </label>

                <label className="form-field">
                  <span>详尽实录正文（按时间线逐场展开的完整过程档案）</span>
                  <textarea
                    className="text-input"
                    rows={12}
                    value={draftDetailed}
                    onChange={(e) => setDraftDetailed(e.target.value)}
                    placeholder="可粘贴或补充逐阶段完整实录…"
                  />
                </label>

                <label className="form-field">
                  <span>拍板与转向（每行一条）</span>
                  <textarea
                    className="text-input"
                    rows={4}
                    value={draftDecisions}
                    onChange={(e) => setDraftDecisions(e.target.value)}
                  />
                </label>

                <label className="form-field">
                  <span>实测事实与踩坑（每行一条）</span>
                  <textarea
                    className="text-input"
                    rows={4}
                    value={draftFindings}
                    onChange={(e) => setDraftFindings(e.target.value)}
                  />
                </label>

                <label className="form-field">
                  <span>未完线头 / 后续接着干（每行一条）</span>
                  <textarea
                    className="text-input"
                    rows={3}
                    value={draftLoops}
                    onChange={(e) => setDraftLoops(e.target.value)}
                  />
                </label>

                <label className="form-field">
                  <span>我的个人补充（线下发生的事、心情、想法）</span>
                  <textarea
                    className="text-input"
                    rows={4}
                    value={draftNotes}
                    onChange={(e) => setDraftNotes(e.target.value)}
                    placeholder="随时写下 Agent 没看到的线下进展或想法…"
                  />
                </label>
              </div>
            ) : journal ? (
              <article className="journal-article">
                <h1 className="journal-article-title">{journal.title}</h1>

                <div className="journal-meta-strip">
                  {journal.status === 'draft' && <span>草稿 · 待核对</span>}
                  <span>汇总自 {journal.session_count} 场会话</span>
                  {journal.agents.length > 0 && (
                    <span>涉及：{journal.agents.map((a) => LIVE_AGENT_LABEL[a] ?? a).join(' / ')}</span>
                  )}
                  {detail?.markdown_path && (
                    <span style={{ fontFamily: 'var(--font-mono)', fontSize: 11 }} title={detail.markdown_path}>
                      <FileText size={11} style={{ verticalAlign: -1, marginRight: 3 }} />
                      journals/{journal.date}.md
                    </span>
                  )}
                </div>

                {/* 核心叙事（支持精读版 / 详尽实录一键切换） */}
                <section className="journal-section">
                  {readMode === 'detailed' ? (
                    journal.detailed_narrative ? (
                      <JournalNarrative text={journal.detailed_narrative} />
                    ) : (
                      <div
                        style={{
                          padding: '22px 20px',
                          borderRadius: 10,
                          border: '1px dashed var(--line)',
                          background: 'var(--surface)',
                          textAlign: 'center',
                          color: 'var(--fg-3)',
                          fontSize: 13,
                        }}
                      >
                        <div>{journal.date} 暂未生成「详尽实录版」，当前可看精读日记，或一键用模型重新提纯双版本。</div>
                        <div style={{ display: 'flex', justifyContent: 'center', gap: 8, marginTop: 12 }}>
                          <button type="button" className="btn btn-sm" onClick={() => setReadMode('standard')}>
                            切回精读日记
                          </button>
                          <button type="button" className="btn btn-primary btn-sm" onClick={() => setGenOpen(true)}>
                            <Sparkles size={12} />
                            <span>模型生成双版本</span>
                          </button>
                        </div>
                      </div>
                    )
                  ) : (
                    <JournalNarrative text={journal.narrative} />
                  )}
                </section>

                {/* 拍板与转向 */}
                {journal.decisions.length > 0 && (
                  <section className="journal-section">
                    <h3 className="journal-sec-title">拍板与转向</h3>
                    <ul className="journal-bullet-list">
                      {journal.decisions.map((item, idx) => (
                        <li key={idx}>{item}</li>
                      ))}
                    </ul>
                  </section>
                )}

                {/* 实测事实与踩坑 */}
                {journal.findings.length > 0 && (
                  <section className="journal-section">
                    <h3 className="journal-sec-title">实测事实与踩坑</h3>
                    <ul className="journal-bullet-list">
                      {journal.findings.map((item, idx) => (
                        <li key={idx}>{item}</li>
                      ))}
                    </ul>
                  </section>
                )}

                {/* 未完线头 */}
                {journal.open_loops.length > 0 && (
                  <section className="journal-section">
                    <h3 className="journal-sec-title">未完线头</h3>
                    <ul className="journal-bullet-list is-loops">
                      {journal.open_loops.map((item, idx) => (
                        <li key={idx}>{item}</li>
                      ))}
                    </ul>
                  </section>
                )}

                {/* 用户个人补充 */}
                <section className="journal-section journal-user-note-box">
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 }}>
                    <h3 className="journal-sec-title" style={{ margin: 0 }}>我的补充笔记</h3>
                    <button type="button" className="btn btn-sm" onClick={startEdit}>
                      <Edit3 size={11} />
                      <span>补写</span>
                    </button>
                  </div>
                  {journal.user_notes ? (
                    <div style={{ whiteSpace: 'pre-wrap', fontSize: 13.5, lineHeight: 1.7, color: 'var(--fg-1)' }}>
                      {journal.user_notes}
                    </div>
                  ) : (
                    <QuickNoteInline onSave={(txt) => void handleQuickSaveNotes(txt)} saving={saving} />
                  )}
                </section>

                {/* 出处会话直达 */}
                {(journal.citations.length > 0 || (activity?.sessions.length ?? 0) > 0) && (
                  <section className="journal-section">
                    <h3 className="journal-sec-title">
                      出处现场（点任意一条回到完整聊天记录）
                    </h3>
                    <div className="journal-citations">
                      {(journal.citations.length > 0
                        ? journal.citations
                        : (activity?.sessions || []).slice(0, 8).map((s) => ({
                            session_id: s.session_id,
                            agent: s.source_agent,
                            time: s.time_hm,
                            title: s.title,
                          }))
                      ).map((c) => (
                        <button
                          key={c.session_id}
                          type="button"
                          className="journal-citation-row"
                          onClick={() => onEnterLiveSession(c.session_id)}
                        >
                          <span style={{ fontFamily: 'var(--font-mono)', fontSize: 11.5, color: 'var(--fg-3)' }}>
                            {c.time}
                          </span>
                          <span style={{ fontSize: 11.5, fontWeight: 650, color: 'var(--brand)' }}>
                            {LIVE_AGENT_LABEL[c.agent] ?? c.agent}
                          </span>
                          <span className="day-row-title">{c.title}</span>
                          <ArrowUpRight size={13} style={{ color: 'var(--fg-3)' }} />
                        </button>
                      ))}
                    </div>
                  </section>
                )}
              </article>
            ) : (
              /* 该活跃日尚未提纯日记时的干净状态 */
              <div className="journal-empty-day">
                <BookOpenCheck size={28} style={{ color: 'var(--brand)', opacity: 0.7 }} />
                <h2 style={{ margin: '8px 0 4px', fontSize: 16, color: 'var(--heading)' }}>
                  {selectedDate} 尚未生成提纯日记
                </h2>
                <div style={{ fontSize: 12.5, color: 'var(--fg-3)' }}>
                  当天共有 {activity?.session_count ?? 0} 场原始记录（
                  {activity ? Object.entries(activity.agent_counts).map(([a, n]) => `${LIVE_AGENT_LABEL[a] ?? a} ${n}`).join(' · ') : '无'}
                  ）。你可以一键用整理模型自动提纯，或手动撰写。
                </div>
                <div style={{ display: 'flex', gap: 8, marginTop: 14 }}>
                  <button type="button" className="btn btn-primary btn-sm" onClick={() => setGenOpen(true)}>
                    <Sparkles size={12} />
                    <span>模型自动提纯这天</span>
                  </button>
                  <button type="button" className="btn btn-sm" onClick={startEdit}>
                    <Edit3 size={12} />
                    <span>手动撰写</span>
                  </button>
                </div>

                {activity && activity.sessions.length > 0 && (
                  <div style={{ width: '100%', marginTop: 24, textAlign: 'left' }}>
                    <div className="rail-group-title" style={{ paddingLeft: 0 }}>
                      当天原始会话 ({activity.sessions.length})
                    </div>
                    <div className="journal-citations">
                      {activity.sessions.slice(0, 12).map((s) => (
                        <button
                          key={s.session_id}
                          type="button"
                          className="journal-citation-row"
                          onClick={() => onEnterLiveSession(s.session_id)}
                        >
                          <span style={{ fontFamily: 'var(--font-mono)', fontSize: 11.5, color: 'var(--fg-3)' }}>
                            {s.time_hm}
                          </span>
                          <span style={{ fontSize: 11.5, fontWeight: 650, color: 'var(--brand)' }}>
                            {LIVE_AGENT_LABEL[s.source_agent] ?? s.source_agent}
                          </span>
                          <span className="day-row-title">{s.title}</span>
                          <ArrowUpRight size={13} style={{ color: 'var(--fg-3)' }} />
                        </button>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      </main>

      {/* 模型自动提纯配置弹窗 */}
      {genOpen && (
        <div className="modal-backdrop" onClick={() => setGenOpen(false)} role="dialog" aria-modal="true">
          <div className="modal-card" style={{ maxWidth: 480, padding: 20 }} onClick={(e) => e.stopPropagation()}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12 }}>
              <strong style={{ fontSize: 15, color: 'var(--heading)' }}>
                自动提纯 {selectedDate} 记忆日记
              </strong>
              <button type="button" className="btn btn-sm" onClick={() => setGenOpen(false)}>
                <X size={13} />
              </button>
            </div>
            <div style={{ fontSize: 12, color: 'var(--fg-3)', marginBottom: 14, lineHeight: 1.55 }}>
              支持任意 OpenAI 兼容接口（API Key 仅用于本次请求，不落盘写入数据库；也可在启动后端前设置环境变量 <code>CORTEX_LLM_*</code> 后留空直连）。
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
              <label className="form-field">
                <span>Base URL</span>
                <input
                  className="text-input"
                  value={llmBaseUrl}
                  onChange={(e) => setLlmBaseUrl(e.target.value)}
                  placeholder="https://api.openai.com/v1"
                />
              </label>
              <label className="form-field">
                <span>Model</span>
                <input
                  className="text-input"
                  value={llmModel}
                  onChange={(e) => setLlmModel(e.target.value)}
                  placeholder="例如 gemini-2.5-pro / deepseek-reasoner / gpt-5"
                />
              </label>
              <label className="form-field">
                <span>API Key（仅内存使用，不存库）</span>
                <input
                  className="text-input"
                  type="password"
                  value={llmKey}
                  onChange={(e) => setLlmKey(e.target.value)}
                  placeholder="sk-..."
                />
              </label>
              {genError && (
                <div style={{ fontSize: 12, color: '#c95343', background: 'rgba(201,83,67,0.08)', padding: '8px 10px', borderRadius: 6 }}>
                  {genError}
                </div>
              )}
              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 6 }}>
                <button type="button" className="btn btn-sm" onClick={() => setGenOpen(false)}>
                  取消
                </button>
                <button
                  type="button"
                  className="btn btn-primary btn-sm"
                  onClick={() => void handleGenerate()}
                  disabled={generating}
                >
                  <Sparkles size={12} />
                  <span>{generating ? '整理模型提纯中…' : '开始提纯生成'}</span>
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function renderInlineRich(text: string) {
  const parts = text.split(/(`[^`]+`|\*\*[^*]+\*\*)/g);
  return parts.map((tok, i) => {
    if (tok.startsWith('`') && tok.endsWith('`') && tok.length >= 2) {
      return (
        <code
          key={i}
          style={{
            fontFamily: 'var(--font-mono)',
            fontSize: '0.86em',
            padding: '1px 5px',
            borderRadius: 4,
            background: 'var(--surface-2, var(--surface))',
            border: '1px solid var(--line)',
          }}
        >
          {tok.slice(1, -1)}
        </code>
      );
    }
    if (tok.startsWith('**') && tok.endsWith('**') && tok.length >= 4) {
      return <strong key={i} style={{ color: 'var(--heading)' }}>{tok.slice(2, -2)}</strong>;
    }
    return <span key={i}>{tok}</span>;
  });
}

function JournalNarrative({ text }: { text: string }) {
  const blocks = text.split(/\n\n+/);
  return (
    <div className="journal-paragraphs">
      {blocks.map((raw, idx) => {
        const b = raw.trim();
        if (!b) return null;
        if (b.startsWith('### ')) {
          return (
            <h3
              key={idx}
              style={{
                margin: '14px 0 2px',
                paddingTop: 10,
                borderTop: idx > 0 ? '1px solid var(--line)' : 'none',
                fontSize: 15.5,
                fontWeight: 700,
                color: 'var(--heading)',
              }}
            >
              {renderInlineRich(b.slice(4))}
            </h3>
          );
        }
        const lines = b.split('\n');
        const isList = lines.every((l) => /^(\s*[-*]\s+|\s*\d+\.\s+)/.test(l));
        if (isList) {
          return (
            <ul key={idx} className="journal-bullet-list" style={{ margin: '2px 0' }}>
              {lines.map((l, li) => (
                <li key={li}>{renderInlineRich(l.replace(/^(\s*[-*]\s+|\s*\d+\.\s+)/, ''))}</li>
              ))}
            </ul>
          );
        }
        return (
          <p key={idx} style={{ margin: 0 }}>
            {lines.map((l, li) => (
              <span key={li}>
                {li > 0 && <br />}
                {renderInlineRich(l)}
              </span>
            ))}
          </p>
        );
      })}
    </div>
  );
}

function QuickNoteInline({
  onSave,
  saving,
}: {
  onSave: (text: string) => void;
  saving: boolean;
}) {
  const [val, setVal] = useState('');
  return (
    <div style={{ display: 'flex', gap: 8 }}>
      <input
        className="text-input"
        style={{ flex: 1 }}
        value={val}
        onChange={(e) => setVal(e.target.value)}
        placeholder="随手补一句今天 Agent 没看到的线下进展、决定或心情…"
        onKeyDown={(e) => {
          if (e.key === 'Enter' && val.trim()) {
            onSave(val.trim());
            setVal('');
          }
        }}
      />
      <button
        type="button"
        className="btn btn-sm"
        disabled={saving || !val.trim()}
        onClick={() => {
          onSave(val.trim());
          setVal('');
        }}
      >
        <Check size={12} />
        <span>记下</span>
      </button>
    </div>
  );
}

function JournalSignals({ onNotify, revision }: {onNotify: (s: string) => void; revision: number}) {
  const [loops, setLoops] = useState<MemoryItem[]>([]);
  const [dreams, setDreams] = useState<MemoryItem[]>([]);
  const [version, setVersion] = useState(0);
  const [busy, setBusy] = useState('');
  useEffect(() => {
    const c = new AbortController();
    async function load(path: string, set: (r: MemoryItem[]) => void) {
      try {
        const data = await cortexRequest<{items: MemoryItem[]}>(path, 'GET', undefined, c.signal);
        if (!c.signal.aborted) set(data.items);
      } catch { if (!c.signal.aborted) set([]); }
    }
    void load('/open-loops?status=open', setLoops);
    void load('/dreams?status=new', setDreams);
    return () => c.abort();
  }, [revision, version]);
  async function change(path: string, id: string, status: string) {
    setBusy(id);
    try {
      await cortexRequest(path, 'PATCH', {id, status});
      setVersion(v => v + 1);
    } catch { onNotify('状态未更新，请重试'); }
    finally { setBusy(''); }
  }
  if (!loops.length && !dreams.length) return null;
  return <div className="cortex-v2-signals">
    {!!loops.length && <details><summary>未完线头 · {loops.length}</summary>
      {loops.map(x => <label key={x.id}><input type="checkbox" checked={false} disabled={!!busy}
        onChange={() => void change('/open-loops', x.id, 'done')} /> {x.text}</label>)}</details>}
    {!!dreams.length && <details><summary>灵感回响 · {dreams.length}</summary>
      {dreams.map(x => <article key={x.id}><p>{x.text}</p>
        <button disabled={!!busy} onClick={() => void change('/dreams',x.id,'pinned')}>收藏</button>{' '}
        <button disabled={!!busy} onClick={() => void change('/dreams',x.id,'dismissed')}>忽略</button></article>)}</details>}
  </div>;
}
