import { useEffect, useState, type Dispatch, type SetStateAction } from 'react';
import { Copy, Search, X } from 'lucide-react';
import {
  fetchExperiences, formatUnixTs, LIVE_AGENT_LABEL, reviewExperience, type Experience,
} from './cortexApi';
import './projectLines.css';
import './experience.css';

export interface ExperienceState {
  query: string;
  search: string;
  selected: string;
  offset?: number;
  drafts: Record<string, { text: string; problem: string; query: string; offset: number }>;
}

const labels = { candidate: '候选 · 待验证', confirmed: '已确认', disabled: '已停用' };

function briefing(item: Experience) {
  return [
    labels[item.status] + ' · ' + item.problem,
    '适用环境：' + (item.environment || '待核对'),
    item.status === 'confirmed' ? '已确认步骤' : '仅观察到以下改动，因果未确认，请先核对环境与证据。',
    ...item.steps.map((step, i) => (i + 1) + '. ' + step),
    '复验：' + (item.verification || '待补充'),
    '记录到后续成功 ' + item.occurrences + ' 次 · 有效 ' + item.helpful + ' · 无效 ' + item.unhelpful,
    ...item.examples.map(e => [e.failure_seq, ...e.edit_seqs, e.success_seq]
      .map(seq => 'cortex:' + e.session_id + '@' + seq).join(' → ') + ' · ' + e.result),
  ].join('\n');
}

export function ExperienceView({ state, setState, refreshNonce, onOpen, onNotify }: {
  state: ExperienceState;
  setState: Dispatch<SetStateAction<ExperienceState>>;
  refreshNonce: number;
  onOpen: (id: string, seq: number) => void;
  onNotify: (message: string) => void;
}) {
  const { query, search, selected, drafts, offset = 0 } = state;
  const [total, setTotal] = useState(0);
  const [items, setItems] = useState<Experience[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [saving, setSaving] = useState(false);
  const patch = (values: Partial<ExperienceState>) => setState(old => ({ ...old, ...values }));

  useEffect(() => {
    const ctrl = new AbortController();
    setLoading(true);
    setError(false);
    fetchExperiences(query, ctrl.signal, offset).then(data => {
      if (!ctrl.signal.aborted) {
        setItems(data.items);
        setTotal(data.total ?? data.items.length);
      }
    }).catch(() => {
      if (!ctrl.signal.aborted) setError(true);
    }).finally(() => {
      if (!ctrl.signal.aborted) setLoading(false);
    });
    return () => ctrl.abort();
  }, [query, refreshNonce, refresh, offset]);

  const item = items.find(x => x.id === selected) ?? items[0];
  const draft = item && drafts[item.id];
  const saved = item?.steps.join('\n') ?? '';
  const steps = (draft?.text ?? saved).split('\n').map(s => s.trim()).filter(Boolean);
  const edit = (text: string) => {
    const next = { ...drafts };
    if (text === saved) delete next[item.id];
    else next[item.id] = { text, problem: item.problem, query, offset };
    patch({ drafts: next });
  };

  async function review(status: Experience['status']) {
    setSaving(true);
    try {
      const result = await reviewExperience(item.id, status === 'confirmed' ? { status, steps } : { status });
      if (!result.ok) throw new Error();
      if (status === 'confirmed' && draft) {
        setState(old => {
          if (old.drafts[item.id] !== draft) return old;
          const next = { ...old.drafts };
          delete next[item.id];
          return { ...old, drafts: next };
        });
      }
      onNotify(status === 'candidate' ? '已恢复为候选' : labels[status]);
      setRefresh(n => n + 1);
    } catch {
      onNotify('保存失败，请重试。手写内容仍保留在记忆页。');
    } finally {
      setSaving(false);
    }
  }

  function submit(value: string) {
    patch({ query: value.trim(), search: value, selected: '', offset: 0 });
    setRefresh(n => n + 1);
  }

  return (
    <div className="pl-layout exp-layout">
      <aside className="pl-sidebar">
        <form onSubmit={e => { e.preventDefault(); submit(search); }}>
          <input aria-label="搜索经验" placeholder="粘贴报错或输入关键词" value={search}
            onChange={e => patch({ search: e.target.value })} />
          {search && <button type="button" aria-label="查看最近经验" onClick={() => submit('')}><X size={14} /></button>}
          <button aria-label="搜索" type="submit"><Search size={15} /></button>
        </form>
        <div className="pl-side-label">{query ? '搜索结果' : '最近经验'} · {total} 条</div>
        {total > 40 && <nav aria-label="经验翻页" className="pl-actions" style={{ padding: '4px 16px' }}>
          <button className="btn btn-sm" type="button" disabled={!offset || loading}
            onClick={() => patch({ selected: '', offset: offset - 40 })}>上一页</button>
          <small>{offset + 1}–{offset + items.length}</small>
          <button className="btn btn-sm" type="button" disabled={offset + items.length >= total || loading}
            onClick={() => patch({ selected: '', offset: offset + 40 })}>下一页</button>
        </nav>}
        <div key={offset} className="pl-list">
          {Object.entries(drafts).filter(([id]) => !items.some(x => x.id === id)).map(([id, d]) => (
            <button key={id} className="pl-item" onClick={() => patch({ selected: id, query: d.query, search: d.query, offset: d.offset })}>
              <strong>未保存 · {d.problem}</strong>
            </button>
          ))}
          {!loading && !error && items.map(x => (
            <button key={x.id} className="pl-item" aria-pressed={item.id === x.id}
              onClick={() => patch({ selected: x.id })}>
              <strong>{x.problem}</strong>
              <small>{labels[x.status]} · {x.occurrences} 场会话{drafts[x.id] && ' · 未保存'}</small>
              <small>{x.environment}</small>
            </button>
          ))}
        </div>
      </aside>
      <main className="pl-body" key={item?.id}>
        {loading ? <div role="status">正在查找经验…</div> : error ? (
          <div role="alert">经验加载失败 <button className="btn btn-sm" onClick={() => setRefresh(n => n + 1)}>重试</button></div>
        ) : !item ? <div role="status">{query ? '没有匹配的经验，试试错误名称。' : '还没有可复验的经验。'}</div> : (
          <article className="pl-content">
            <header>
              <div>
                <small>{labels[item.status]} · {formatUnixTs(item.updated_at)}</small>
                <h2>{item.problem}</h2>
              </div>
              <button className="btn btn-sm" disabled={!!draft || item.status === 'disabled'} onClick={async () => {
                try {
                  await navigator.clipboard.writeText(briefing(item));
                  onNotify('已复制经验和证据位置');
                } catch { onNotify('复制失败，请检查剪贴板权限'); }
              }}><Copy size={13} />复制给其他 Agent</button>
            </header>
            <section>
              <h3>适用环境</h3>
              <div>{item.environment || '环境待核对'}</div>
              <div className="pl-meta">记录到后续成功 {item.occurrences} 次　·　验证反馈　有效 {item.helpful}　无效 {item.unhelpful}</div>
            </section>
            <section className="pl-brief">
              <h3>{item.status === 'confirmed' ? '解决步骤' : '已观察改动'}</h3>
              {item.status === 'candidate' && <div>这些改动发生在失败与成功之间，具体哪一步起效仍待验证。</div>}
              {item.status === 'disabled' ? <>
                <pre>{saved}</pre>
                <button className="btn btn-sm" disabled={saving} onClick={() => void review('candidate')}>恢复为候选</button>
              </> : <>
                <textarea aria-label="解决步骤" value={draft?.text ?? saved} rows={Math.min(10, Math.max(3, steps.length + 1))}
                  disabled={saving} placeholder="每行写一步，确认前请核对证据" onChange={e => edit(e.target.value)} />
                <div className="pl-actions">
                  <button className="btn btn-sm" disabled={saving || !steps.length || (!draft && item.status === 'confirmed')}
                    onClick={() => void review('confirmed')}>确认并保存</button>
                  <button className="btn btn-sm" disabled={saving || !!draft} onClick={() => void review('disabled')}>停用</button>
                  {draft && <>
                    <button className="btn btn-sm" disabled={saving} onClick={() => edit(saved)}>撤销修改</button>
                    <small>未保存，离开记忆页后会丢失</small>
                  </>}
                </div>
              </>}
            </section>
            <section><h3>复验方法</h3><pre>{item.verification || '暂无复验方法'}</pre></section>
            <section>
              <h3>原始证据</h3>
              {!item.examples.length && <small>暂无可跳转的记录</small>}
              {item.examples.map(e => (
                <div className="exp-evidence" key={e.session_id + ':' + e.failure_seq}>
                  <small>{LIVE_AGENT_LABEL[e.agent] ?? e.agent}</small>
                  <button onClick={() => onOpen(e.session_id, e.failure_seq)}>失败 #{e.failure_seq}</button>
                  {e.edit_seqs.map(seq => <button key={seq} onClick={() => onOpen(e.session_id, seq)}>改动 #{seq}</button>)}
                  <button onClick={() => onOpen(e.session_id, e.success_seq)}>成功 #{e.success_seq} · {e.result}</button>
                </div>
              ))}
            </section>
          </article>
        )}
      </main>
    </div>
  );
}
