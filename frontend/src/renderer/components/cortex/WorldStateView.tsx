import { useEffect, useState } from 'react';
import { cortexRequest, type WorldEntity } from './cortexApi';

const fresh = () => ({ key: '', name: '', kind: 'device', aliases: '', summary: '' });
export function WorldStateView({ onNotify }: { onNotify: (s: string) => void }) {
  const [query, setQuery] = useState('');
  const [rows, setRows] = useState<WorldEntity[]>([]);
  const [history, setHistory] = useState<{key: string; rows: WorldEntity[]} | null>(null);
  const [expanded, setExpanded] = useState('');
  const [draft, setDraft] = useState<ReturnType<typeof fresh> | null>(null);
  const [original, setOriginal] = useState('');
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState('');
  useEffect(() => {
    const c = new AbortController();
    const timer = setTimeout(() => {
      const path = query.trim() ? '/world-state/query?' + new URLSearchParams({q: query.trim()}) : '/world-state';
      void cortexRequest<{items: WorldEntity[]}>(path, 'GET', undefined, c.signal)
        .then(data => { if (!c.signal.aborted) { setRows(data.items); setError(''); } })
        .catch(() => { if (!c.signal.aborted) { setRows([]); setError('无法读取现实档案'); } });
    }, 180);
    return () => { clearTimeout(timer); c.abort(); };
  }, [query, revision]);
  useEffect(() => {
    if (!expanded) return;
    const c = new AbortController();
    void cortexRequest<{items: WorldEntity[]}>('/world-state/' + encodeURIComponent(expanded) + '/history', 'GET', undefined, c.signal)
      .then(data => { if (!c.signal.aborted) setHistory({key: expanded, rows: data.items}); })
      .catch(() => { if (!c.signal.aborted) onNotify('无法读取版本历史'); });
    return () => c.abort();
  }, [expanded, revision, onNotify]);
  async function change(key?: string) {
    if (busy) return;
    setBusy(true);
    try {
      if (key) await cortexRequest('/world-state?' + new URLSearchParams({key}), 'DELETE');
      else if (draft) await cortexRequest('/world-state', original ? 'PUT' : 'POST', {
        ...draft, aliases: draft.aliases.split(/[,，\n]/u).map(s => s.trim()).filter(Boolean),
      });
      setDraft(null); setExpanded(''); setRevision(n => n + 1);
    } catch (e) { onNotify(e instanceof Error ? e.message : '保存失败'); }
    finally { setBusy(false); }
  }
  return <section className="cortex-v2-pane">
    <div className="cortex-v2-tools"><input aria-label="检索现实档案" placeholder="例如：去另一台电脑看日志" value={query}
      onChange={e => setQuery(e.target.value)} /><button onClick={() => { setOriginal(''); setDraft(fresh()); }}>新增实体</button></div>
    {error && <p role="status">{error}</p>}
    {draft && <form className="cortex-v2-form" onSubmit={e => { e.preventDefault(); void change(); }}>
      {([['key','唯一标识'],['name','名称'],['kind','类别'],['aliases','别名（逗号分隔）'],['summary','摘要']] as const).map(([k,label]) =>
        <label key={k}>{label}<input required={['key','kind','name'].includes(k)} value={draft[k]}
          disabled={busy || (k === 'key' && !!original)} onChange={e => setDraft({...draft,[k]:e.target.value})}/></label>)}
      <div><button disabled={busy}>保存</button> <button type="button" disabled={busy} onClick={() => setDraft(null)}>取消</button></div>
    </form>}
    {rows.map(row => <article className="cortex-v2-card" key={row.key}>
      <h3>{row.name} <small>{row.kind}</small></h3><p>{row.summary}</p><p>{row.aliases.join(' · ')}</p>
      <button onClick={() => { setOriginal(row.key); setDraft({ key: row.key, name: row.name, kind: row.kind, summary: row.summary, aliases: row.aliases.join('，') }); }}>编辑</button>{' '}
      <button aria-expanded={expanded === row.key} onClick={() => setExpanded(expanded === row.key ? '' : row.key)}>版本历史</button>{' '}
      <button disabled={busy} onClick={() => void change(row.key)}>作废</button>
      {expanded === row.key && history?.key === row.key && <ol>{history.rows.map(h =>
        <li key={h.version}>v{h.version} · {h.name} · {h.aliases.join('、')} · {h.summary}</li>)}</ol>}
    </article>)}
  </section>;
}
