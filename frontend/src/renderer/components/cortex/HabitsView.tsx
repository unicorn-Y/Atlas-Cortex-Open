import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Check,
  Edit3,
  History,
  Lock,
  Plus,
  Send,
  Sparkles,
  Trash2,
  Unlock,
  X,
} from 'lucide-react';
import {
  LIVE_AGENT_LABEL,
  applyHabitsSync,
  cortexRequest, type ProfileSection,
  createHabitApi,
  deleteHabitApi,
  fetchHabitHistory,
  fetchHabits,
  fetchHabitsSyncPreview,
  formatUnixTs,
  updateHabitApi,
  type LiveHabit,
  type LiveHabitHistoryItem,
  type LiveHabitSyncTarget,
  type LiveHabitsResponse,
} from './cortexApi';

interface HabitsViewProps {
  onEnterLiveSession: (sessionId: string) => void;
  onNotify: (msg: string) => void;
}

const CAT_LABELS: Record<string, string> = {
  all: '全部',
  communication: '沟通表达',
  coding: '编码工程',
  environment: '环境与工具',
  security: '安全隐私',
  ui_taste: '界面与审美',
};

const STRENGTH_LABELS: Record<string, string> = {
  must: '铁律',
  prefer: '偏好',
  hint: '提示',
};

const AGENT_SCOPE_OPTIONS = [
  { id: 'all', label: '全部 Agent' },
  { id: 'antigravity', label: '反重力' },
  { id: 'codex', label: 'Codex' },
  { id: 'zcode', label: 'ZCode' },
  { id: 'hermes', label: 'Hermes' },
  { id: 'dsh', label: 'DSH' },
];

export function HabitsView(props: HabitsViewProps) {
  const [mode, setMode] = useState('habits');
  return <div className="cortex-v2-stack"><nav className="cortex-v2-tools" aria-label="习惯与档案">
    {([['habits','个人习惯'],['profile','活体人物档案 (L2)'],['brief','外部总览同步 (≤1200 tok)']] as const).map(([id,title]) =>
      <button key={id} aria-pressed={mode === id} onClick={() => setMode(id)}>{title}</button>)}
  </nav>{mode === 'profile' ? <ProfileEditor onNotify={props.onNotify}/> :
    mode === 'brief' ? <BriefSync onNotify={props.onNotify}/> : <PersonalHabits {...props}/>}</div>;
}

function PersonalHabits({ onEnterLiveSession, onNotify }: HabitsViewProps) {
  const [data, setData] = useState<LiveHabitsResponse | null>(null);
  const [catFilter, setCatFilter] = useState<string>('all');
  const [search, setSearch] = useState('');

  // 新建 / 编辑弹窗
  const [editorOpen, setEditorOpen] = useState(false);
  const [editingHabit, setEditingHabit] = useState<LiveHabit | null>(null);
  const [fCat, setFCat] = useState('communication');
  const [fTitle, setFTitle] = useState('');
  const [fContent, setFContent] = useState('');
  const [fStrength, setFStrength] = useState('prefer');
  const [fScopes, setFScopes] = useState<string[]>(['all']);
  const [fLocked, setFLocked] = useState(false);
  const [fReason, setFReason] = useState('');

  // 演化历史弹窗
  const [historyHabit, setHistoryHabit] = useState<LiveHabit | null>(null);
  const [historyItems, setHistoryItems] = useState<LiveHabitHistoryItem[]>([]);

  // 跨 Agent 同步预览抽屉
  const [syncOpen, setSyncOpen] = useState(false);
  const [syncPreviews, setSyncPreviews] = useState<LiveHabitSyncTarget[]>([]);
  const [selectedSyncAgents, setSelectedSyncAgents] = useState<string[]>(['export']);
  const [previewAgent, setPreviewAgent] = useState<string>('codex');
  const [applyingSync, setApplyingSync] = useState(false);

  const reload = useCallback(async () => {
    const res = await fetchHabits();
    setData(res);
  }, []);

  useEffect(() => {
    void reload();
  }, [reload]);

  const candidates = useMemo(
    () => (data?.items || []).filter((h) => h.status === 'candidate'),
    [data],
  );

  const mainHabits = useMemo(() => {
    const q = search.trim().toLowerCase();
    return (data?.items || []).filter((h) => {
      if (h.status === 'candidate') return false;
      if (catFilter !== 'all' && h.category !== catFilter) return false;
      if (q && !h.title.toLowerCase().includes(q) && !h.content.toLowerCase().includes(q)) {
        return false;
      }
      return true;
    });
  }, [data, catFilter, search]);

  const openCreate = () => {
    setEditingHabit(null);
    setFCat('communication');
    setFTitle('');
    setFContent('');
    setFStrength('prefer');
    setFScopes(['all']);
    setFLocked(false);
    setFReason('');
    setEditorOpen(true);
  };

  const openEdit = (h: LiveHabit) => {
    setEditingHabit(h);
    setFCat(h.category);
    setFTitle(h.title);
    setFContent(h.content);
    setFStrength(h.strength);
    setFScopes(h.scope_agents.length ? h.scope_agents : ['all']);
    setFLocked(h.locked);
    setFReason('');
    setEditorOpen(true);
  };

  const toggleScope = (id: string) => {
    if (id === 'all') {
      setFScopes(['all']);
      return;
    }
    setFScopes((prev) => {
      const cleaned = prev.filter((x) => x !== 'all');
      const exists = cleaned.includes(id);
      const next = exists ? cleaned.filter((x) => x !== id) : [...cleaned, id];
      return next.length ? next : ['all'];
    });
  };

  const handleSaveHabit = async () => {
    if (!fTitle.trim() || !fContent.trim()) {
      onNotify('请填写习惯标题与具体内容');
      return;
    }
    if (editingHabit) {
      await updateHabitApi(editingHabit.id, {
        category: fCat,
        title: fTitle.trim(),
        content: fContent.trim(),
        strength: fStrength,
        scope_agents: fScopes,
        locked: fLocked,
        status: editingHabit.status === 'candidate' ? 'active' : editingHabit.status,
        reason: fReason.trim() || '手动修改',
      });
      onNotify(`已更新习惯：${fTitle.trim()}`);
    } else {
      await createHabitApi({
        category: fCat,
        title: fTitle.trim(),
        content: fContent.trim(),
        strength: fStrength,
        scope_agents: fScopes,
        locked: fLocked,
      });
      onNotify(`已新增习惯：${fTitle.trim()}`);
    }
    setEditorOpen(false);
    await reload();
  };

  const handleAdoptCandidate = async (h: LiveHabit) => {
    await updateHabitApi(h.id, { status: 'active', reason: '用户审批采纳' });
    await reload();
    onNotify(`已采纳生效：${h.title}`);
  };

  const handleRejectCandidate = async (h: LiveHabit) => {
    await deleteHabitApi(h.id);
    await reload();
    onNotify(`已忽略候选习惯：${h.title}`);
  };

  const handleToggleActive = async (h: LiveHabit) => {
    const nextStatus = h.status === 'active' ? 'disabled' : 'active';
    await updateHabitApi(h.id, { status: nextStatus, reason: nextStatus === 'active' ? '重新启用' : '暂停使用' });
    await reload();
    onNotify(nextStatus === 'active' ? `已启用：${h.title}` : `已停用：${h.title}`);
  };

  const handleToggleLock = async (h: LiveHabit) => {
    await updateHabitApi(h.id, { locked: !h.locked });
    await reload();
  };

  const handleDelete = async (h: LiveHabit) => {
    await deleteHabitApi(h.id);
    await reload();
    onNotify(`已删除习惯：${h.title}`);
  };

  const openHistory = async (h: LiveHabit) => {
    setHistoryHabit(h);
    const items = await fetchHabitHistory(h.id);
    setHistoryItems(items);
  };

  const openSyncDrawer = async () => {
    const previews = await fetchHabitsSyncPreview();
    setSyncPreviews(previews);
    setPreviewAgent(previews[0]?.agent || 'codex');
    setSyncOpen(true);
  };

  const handleApplySync = async () => {
    if (!selectedSyncAgents.length) {
      onNotify('请先勾选至少一个同步目标');
      return;
    }
    setApplyingSync(true);
    try {
      const res = await applyHabitsSync(selectedSyncAgents);
      const okCount = res.results.filter((r) => r.ok).length;
      onNotify(`已安全同步到 ${okCount}/${res.results.length} 个目标（自动保留 .cortex-bak 备份）`);
      await reload();
      const refreshed = await fetchHabitsSyncPreview();
      setSyncPreviews(refreshed);
    } finally {
      setApplyingSync(false);
    }
  };

  const budgetRatio = data
    ? Math.min(100, Math.round((data.budget.est_tokens / data.budget.recommended_max_tokens) * 100))
    : 0;

  return (
    <div className="daily-memory-root">
      {/* 顶部控制与 Token 预算条 */}
      <div className="daily-top-panel">
        <div className="daily-header-row">
          <div style={{ display: 'flex', alignItems: 'baseline', gap: 12, flexWrap: 'wrap' }}>
            <h1 style={{ margin: 0, fontSize: 18, fontWeight: 700, color: 'var(--heading)' }}>
              我的习惯
            </h1>
            {data && (
              <span style={{ fontSize: 12, color: 'var(--fg-3)' }}>
                生效中 <strong style={{ color: 'var(--heading)' }}>{data.counts.active}</strong> 条 ·
                待确认 <strong style={{ color: 'var(--brand)' }}>{data.counts.candidate}</strong> 条 ·
                预计占用 <strong style={{ fontFamily: 'var(--font-mono)', color: 'var(--heading)' }}>~{data.budget.est_tokens}</strong> tokens
                （建议 ≤ {data.budget.recommended_max_tokens}）
              </span>
            )}
          </div>

          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
            <button type="button" className="btn btn-sm" onClick={openCreate}>
              <Plus size={13} />
              <span>新增习惯</span>
            </button>
            <button type="button" className="btn btn-primary btn-sm" onClick={() => void openSyncDrawer()}>
              <Send size={12} />
              <span>预览并同步到各 Agent</span>
            </button>
          </div>
        </div>

        {/* Token 预算进度细条 */}
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <div style={{ flex: 1, height: 5, borderRadius: 99, background: 'var(--line)', overflow: 'hidden' }}>
            <div
              style={{
                width: `${budgetRatio}%`,
                height: '100%',
                background: budgetRatio > 85 ? '#c95343' : 'var(--brand)',
                transition: 'width 0.2s ease',
              }}
            />
          </div>
          <span style={{ fontSize: 11, color: 'var(--fg-3)', fontFamily: 'var(--font-mono)' }}>
            上下文预算 {budgetRatio}%
          </span>
        </div>

        <div className="daily-filter-row">
          <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
            {Object.entries(CAT_LABELS).map(([k, label]) => (
              <button
                key={k}
                type="button"
                className={`agent-pill-btn ${catFilter === k ? 'is-active' : ''}`}
                onClick={() => setCatFilter(k)}
              >
                {label}
              </button>
            ))}
          </div>
          <input
            className="text-input"
            style={{ width: 220, maxWidth: '100%' }}
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="搜索习惯关键词…"
          />
        </div>
      </div>

      {/* 主体滚动区 */}
      <div className="daily-stream-scroll">
        <div className="daily-stream-inner">
          {/* 待确认候选习惯（AI 从对话纠偏里新发现的） */}
          {candidates.length > 0 && (
            <section className="habit-candidate-panel">
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginBottom: 10 }}>
                <Sparkles size={14} style={{ color: 'var(--brand)' }} />
                <strong style={{ fontSize: 13.5, color: 'var(--heading)' }}>
                  从近期对话新发现的候选习惯（{candidates.length} 条待你拍板）
                </strong>
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                {candidates.map((c) => (
                  <div key={c.id} className="habit-candidate-card">
                    <div style={{ minWidth: 0, flex: 1 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                        <span className="pill-brand">{CAT_LABELS[c.category] ?? c.category}</span>
                        <span className="habit-strength-tag is-must">
                          {STRENGTH_LABELS[c.strength] ?? c.strength}
                        </span>
                        <strong style={{ fontSize: 13.5, color: 'var(--heading)' }}>{c.title}</strong>
                      </div>
                      <div style={{ fontSize: 12.8, color: 'var(--fg-1)', marginTop: 6, lineHeight: 1.55 }}>
                        {c.content}
                      </div>
                      {c.source_note && (
                        <div style={{ fontSize: 11.5, color: 'var(--fg-3)', marginTop: 5 }}>
                          来源依据：{c.source_note}
                          {c.source_session_id && (
                            <button
                              type="button"
                              className="inline-link-btn"
                              onClick={() => onEnterLiveSession(c.source_session_id)}
                            >
                              查看原会话 →
                            </button>
                          )}
                        </div>
                      )}
                    </div>
                    <div style={{ display: 'flex', gap: 6, flexShrink: 0, alignItems: 'center' }}>
                      <button
                        type="button"
                        className="btn btn-primary btn-sm"
                        onClick={() => void handleAdoptCandidate(c)}
                      >
                        <Check size={12} />
                        <span>采纳生效</span>
                      </button>
                      <button type="button" className="btn btn-sm" onClick={() => openEdit(c)}>
                        <Edit3 size={12} />
                        <span>改完采纳</span>
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => void handleRejectCandidate(c)}
                        title="忽略删除"
                      >
                        <X size={12} />
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            </section>
          )}

          {/* 正式习惯列表 */}
          <div className="habit-grid">
            {mainHabits.map((h) => {
              const disabled = h.status === 'disabled';
              return (
                <article key={h.id} className={`habit-card ${disabled ? 'is-disabled' : ''}`}>
                  <div className="habit-card-top">
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                      <span className={`habit-strength-tag is-${h.strength}`}>
                        {STRENGTH_LABELS[h.strength] ?? h.strength}
                      </span>
                      <span className="day-ws-chip">{CAT_LABELS[h.category] ?? h.category}</span>
                      <span style={{ fontSize: 11, color: 'var(--fg-3)', fontFamily: 'var(--font-mono)' }}>
                        v{h.version}
                      </span>
                    </div>

                    <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
                      <button
                        type="button"
                        className="icon-mini-btn"
                        onClick={() => void handleToggleLock(h)}
                        title={h.locked ? '已锁定（AI 不可自动修改）' : '未锁定'}
                      >
                        {h.locked ? <Lock size={12} style={{ color: 'var(--brand)' }} /> : <Unlock size={12} />}
                      </button>
                      <button
                        type="button"
                        className="icon-mini-btn"
                        onClick={() => void openHistory(h)}
                        title="查看演化历史"
                      >
                        <History size={12} />
                      </button>
                      <button
                        type="button"
                        className="icon-mini-btn"
                        onClick={() => openEdit(h)}
                        title="修改习惯"
                      >
                        <Edit3 size={12} />
                      </button>
                      <button
                        type="button"
                        className="icon-mini-btn"
                        onClick={() => void handleDelete(h)}
                        title="删除习惯"
                      >
                        <Trash2 size={12} />
                      </button>
                    </div>
                  </div>

                  <h3 style={{ margin: '8px 0 6px', fontSize: 14, fontWeight: 650, color: 'var(--heading)' }}>
                    {h.title}
                  </h3>
                  <p style={{ margin: 0, fontSize: 12.8, lineHeight: 1.6, color: 'var(--fg-2)' }}>
                    {h.content}
                  </p>

                  <div className="habit-card-foot">
                    <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                      {h.scope_agents.includes('all') ? (
                        <span className="day-ws-chip">全部 Agent</span>
                      ) : (
                        h.scope_agents.map((a) => (
                          <span key={a} className="day-ws-chip">
                            {LIVE_AGENT_LABEL[a] ?? a}
                          </span>
                        ))
                      )}
                    </div>

                    <button
                      type="button"
                      className={`btn btn-sm ${disabled ? '' : 'is-active-toggle'}`}
                      onClick={() => void handleToggleActive(h)}
                    >
                      {disabled ? '已停用 · 点击启用' : '生效中'}
                    </button>
                  </div>
                </article>
              );
            })}
          </div>
        </div>
      </div>

      {/* 新建 / 编辑习惯弹窗 */}
      {editorOpen && (
        <div className="modal-backdrop" onClick={() => setEditorOpen(false)} role="dialog" aria-modal="true">
          <div className="modal-card" style={{ maxWidth: 520, padding: 20 }} onClick={(e) => e.stopPropagation()}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 14 }}>
              <strong style={{ fontSize: 15, color: 'var(--heading)' }}>
                {editingHabit ? '修改习惯（自动记录新版本）' : '新增个人习惯'}
              </strong>
              <button type="button" className="btn btn-sm" onClick={() => setEditorOpen(false)}>
                <X size={13} />
              </button>
            </div>

            <div style={{ display: 'flex', flexDirection: 'column', gap: 11 }}>
              <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 10 }}>
                <label className="form-field">
                  <span>分类</span>
                  <select className="text-input" value={fCat} onChange={(e) => setFCat(e.target.value)}>
                    {Object.entries(CAT_LABELS)
                      .filter(([k]) => k !== 'all')
                      .map(([k, l]) => (
                        <option key={k} value={k}>
                          {l}
                        </option>
                      ))}
                  </select>
                </label>
                <label className="form-field">
                  <span>执行强度</span>
                  <select className="text-input" value={fStrength} onChange={(e) => setFStrength(e.target.value)}>
                    <option value="must">铁律（必须严格遵守）</option>
                    <option value="prefer">偏好（优先采用）</option>
                    <option value="hint">提示（参考建议）</option>
                  </select>
                </label>
              </div>

              <label className="form-field">
                <span>习惯标题（简短一眼懂）</span>
                <input
                  className="text-input"
                  value={fTitle}
                  onChange={(e) => setFTitle(e.target.value)}
                  placeholder="例如：修改代码前先说清影响范围"
                />
              </label>

              <label className="form-field">
                <span>具体要求（写给所有 Agent 直接照办的清晰指令）</span>
                <textarea
                  className="text-input"
                  rows={4}
                  value={fContent}
                  onChange={(e) => setFContent(e.target.value)}
                  placeholder="具体说明希望 Agent 怎么做、不要怎么做…"
                />
              </label>

              <div className="form-field">
                <span>适用 Agent 范围</span>
                <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                  {AGENT_SCOPE_OPTIONS.map((opt) => (
                    <button
                      key={opt.id}
                      type="button"
                      className={`agent-pill-btn ${fScopes.includes(opt.id) ? 'is-active' : ''}`}
                      onClick={() => toggleScope(opt.id)}
                    >
                      {opt.label}
                    </button>
                  ))}
                </div>
              </div>

              {editingHabit && (
                <label className="form-field">
                  <span>本次更新原因（可选，写入演化历史）</span>
                  <input
                    className="text-input"
                    value={fReason}
                    onChange={(e) => setFReason(e.target.value)}
                    placeholder="例如：放宽了约束 / 切换了新工作流"
                  />
                </label>
              )}

              <label style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 12.5, color: 'var(--fg-2)' }}>
                <input type="checkbox" checked={fLocked} onChange={(e) => setFLocked(e.target.checked)} />
                <span>锁定此条（禁止后续 AI 整理进程擅自修改）</span>
              </label>

              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 6 }}>
                <button type="button" className="btn btn-sm" onClick={() => setEditorOpen(false)}>
                  取消
                </button>
                <button type="button" className="btn btn-primary btn-sm" onClick={() => void handleSaveHabit()}>
                  <Check size={12} />
                  <span>保存习惯</span>
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* 演化历史弹窗 */}
      {historyHabit && (
        <div className="modal-backdrop" onClick={() => setHistoryHabit(null)} role="dialog" aria-modal="true">
          <div className="modal-card" style={{ maxWidth: 500, padding: 20 }} onClick={(e) => e.stopPropagation()}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12 }}>
              <strong style={{ fontSize: 14.5, color: 'var(--heading)' }}>
                习惯演化历史 · {historyHabit.title}
              </strong>
              <button type="button" className="btn btn-sm" onClick={() => setHistoryHabit(null)}>
                <X size={13} />
              </button>
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10, maxHeight: '60vh', overflowY: 'auto' }}>
              {historyItems.map((it) => (
                <div
                  key={it.version}
                  style={{
                    padding: '10px 12px',
                    borderRadius: 8,
                    border: '1px solid var(--line)',
                    background: 'var(--bg)',
                  }}
                >
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11.5, color: 'var(--fg-3)' }}>
                    <span>
                      <strong style={{ color: 'var(--brand)' }}>v{it.version}</strong> · {it.reason}
                    </span>
                    <span>{formatUnixTs(it.changed_at)}</span>
                  </div>
                  <div style={{ fontWeight: 600, fontSize: 13, color: 'var(--heading)', marginTop: 4 }}>
                    {it.title}
                  </div>
                  <div style={{ fontSize: 12.5, color: 'var(--fg-2)', marginTop: 3, lineHeight: 1.55 }}>
                    {it.content}
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>
      )}

      {/* 跨 Agent 同步预览与安全下发弹窗 */}
      {syncOpen && (
        <div className="modal-backdrop" onClick={() => setSyncOpen(false)} role="dialog" aria-modal="true">
          <div className="modal-card" style={{ maxWidth: 780, padding: 20 }} onClick={(e) => e.stopPropagation()}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 }}>
              <strong style={{ fontSize: 15, color: 'var(--heading)' }}>
                跨 Agent 习惯同步（托管区块安全更新，自动留 .cortex-bak 备份）
              </strong>
              <button type="button" className="btn btn-sm" onClick={() => setSyncOpen(false)}>
                <X size={13} />
              </button>
            </div>

            <div style={{ display: 'grid', gridTemplateColumns: '260px minmax(0, 1fr)', gap: 14, marginTop: 10 }}>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                <div className="rail-group-title" style={{ paddingLeft: 0 }}>勾选要写入的目标</div>
                {syncPreviews.map((t) => {
                  const checked = selectedSyncAgents.includes(t.agent);
                  return (
                    <div
                      key={t.agent}
                      className={`sync-target-row ${previewAgent === t.agent ? 'is-active' : ''}`}
                      onClick={() => setPreviewAgent(t.agent)}
                    >
                      <input
                        type="checkbox"
                        checked={checked}
                        onClick={(e) => e.stopPropagation()}
                        onChange={() =>
                          setSelectedSyncAgents((prev) =>
                            checked ? prev.filter((x) => x !== t.agent) : [...prev, t.agent],
                          )
                        }
                      />
                      <div style={{ minWidth: 0, flex: 1 }}>
                        <div style={{ fontSize: 12.5, fontWeight: 600, color: 'var(--heading)' }}>{t.label}</div>
                        <div
                          style={{
                            fontSize: 10.5,
                            color: 'var(--fg-3)',
                            fontFamily: 'var(--font-mono)',
                            overflow: 'hidden',
                            textOverflow: 'ellipsis',
                            whiteSpace: 'nowrap',
                          }}
                          title={t.path}
                        >
                          {t.path}
                        </div>
                        <div style={{ fontSize: 10.5, color: 'var(--brand)', marginTop: 2 }}>
                          ~{t.est_tokens ?? 0} tokens · {t.has_managed_block ? '已有托管块' : t.exists ? '追加托管块' : '将新建'}
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>

              <div style={{ display: 'flex', flexDirection: 'column', minWidth: 0 }}>
                <div className="rail-group-title" style={{ paddingLeft: 0 }}>
                  预览将写入的托管区块内容
                </div>
                <pre
                  style={{
                    margin: 0,
                    padding: '12px 14px',
                    borderRadius: 8,
                    border: '1px solid var(--line)',
                    background: 'var(--bg)',
                    fontFamily: 'var(--font-mono)',
                    fontSize: 11.5,
                    lineHeight: 1.55,
                    maxHeight: 360,
                    overflowY: 'auto',
                    whiteSpace: 'pre-wrap',
                    wordBreak: 'break-word',
                    color: 'var(--fg-1)',
                  }}
                >
                  {syncPreviews.find((x) => x.agent === previewAgent)?.compiled_markdown || '（无匹配习惯）'}
                </pre>
              </div>
            </div>

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 14 }}>
              <button type="button" className="btn btn-sm" onClick={() => setSyncOpen(false)}>
                关闭
              </button>
              <button
                type="button"
                className="btn btn-primary btn-sm"
                onClick={() => void handleApplySync()}
                disabled={applyingSync || selectedSyncAgents.length === 0}
              >
                <Send size={12} />
                <span>{applyingSync ? '写入中…' : `确认同步选中的 ${selectedSyncAgents.length} 个目标`}</span>
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function ProfileEditor({ onNotify }: {onNotify: (s: string) => void}) {
  const [rows, setRows] = useState<ProfileSection[]>([]);
  const [pending, setPending] = useState(false);
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState('');
  const [drafts, setDrafts] = useState<Record<string, {content: string; locked: boolean}>>({});
  useEffect(() => {
    const c = new AbortController();
    void cortexRequest<{sections: ProfileSection[]}>('/profile', 'GET', undefined, c.signal)
      .then(d => { if (!c.signal.aborted) {setRows(d.sections); setError('');} })
      .catch(() => { if (!c.signal.aborted) setError('无法读取档案'); });
    return () => c.abort();
  }, [revision]);
  async function save(key?: string) {
    if (pending) return;
    setPending(true);
    try {
      if (key) {
        await cortexRequest('/profile', 'PUT', {key, ...drafts[key]});
        setDrafts(prev => { const rest = {...prev}; delete rest[key]; return rest; });
      } else await cortexRequest('/profile/synthesize', 'POST');
      setRevision(v => v + 1);
    } catch { onNotify('档案未更新，请重试'); } finally { setPending(false); }
  }
  return <section className="cortex-v2-pane">
    <button disabled={pending || !!Object.keys(drafts).length} onClick={() => void save()}>从近期记忆合成</button>
    {error && <p role="status">{error}</p>}
    {rows.map(row => {
      const current = drafts[row.key] || row;
      return <article key={row.key} className="cortex-v2-card"><h3>{row.title}</h3>
        <textarea rows={5} maxLength={16000} aria-label={row.title} disabled={pending} value={current.content}
          onChange={e => setDrafts({...drafts,[row.key]: {locked: current.locked,content:e.target.value}})}/>
        <label><input type="checkbox" disabled={pending} checked={current.locked}
          onChange={e => setDrafts({...drafts,[row.key]:{content: current.content,locked:e.target.checked}})}/> 锁定，自动合成不覆盖</label>{' '}
        <button disabled={pending || !drafts[row.key]} onClick={() => void save(row.key)}>保存</button>
      </article>;
    })}
  </section>;
}

function BriefSync({ onNotify }: {onNotify: (s: string) => void}) {
  const [targets, setTargets] = useState<LiveHabitSyncTarget[]>([]);
  const [agent, setAgent] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const c = new AbortController();
    void cortexRequest<{targets:LiveHabitSyncTarget[]}>('/brief/preview','GET',undefined,c.signal)
      .then(d => {if (!c.signal.aborted) { setTargets(d.targets); setError(''); }})
      .catch(() => {if (!c.signal.aborted) setError('无法读取总览预览');});
    return () => c.abort();
  }, [revision]);
  const target = targets.find(t => t.agent === agent) || targets[0];
  async function apply() {
    if (!target || busy) return;
    setBusy(true);
    try {
      const r = await cortexRequest<{results: {ok:boolean}[]}>('/brief/apply','POST',{agents:[target.agent]});
      onNotify(r.results.length === 1 && r.results[0].ok ? '托管区块已同步' : '未能同步，请检查目标');
      setRevision(v => v + 1);
    } catch { onNotify('未能同步，请检查目标'); } finally {setBusy(false);}
  }
  return <section className="cortex-v2-pane">{error && <p role="status">{error}</p>}
    {target && <><div className="cortex-v2-tools"><label>目标 <select disabled={busy} value={target.agent} onChange={e => setAgent(e.target.value)}>
      {targets.map(t => <option key={t.agent} value={t.agent}>{t.label}</option>)}</select></label>
      <span>{target.est_tokens ?? 0} / 1200 tokens（预算上界）</span></div>
      <p>{target.path}</p><pre>{target.compiled_markdown}</pre>
      <button disabled={busy} onClick={() => void apply()}>同步到 {target.label}</button></>}
  </section>;
}
