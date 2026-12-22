import { useEffect, useState } from 'react';
import { ArrowUpRight, Copy, Pin, Search, X } from 'lucide-react';
import {
  fetchProjectLines, fetchHandoff, setProjectFocus, LIVE_AGENT_LABEL,
  type ProjectLine, type ProjectHandoff, type HandoffExcerpt,
} from './cortexApi';
import './projectLines.css';

const time = (ts: number) => new Date(ts * 1000).toLocaleString('zh-CN', {
  timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', year: 'numeric',
  hour: '2-digit', minute: '2-digit', hour12: false,
});
const agent = (key: string) => LIVE_AGENT_LABEL[key] ?? key;
const kind = { workspace: '同一工作区', topic: '主题匹配', chain: '会话引用' };

type Props = {
  query: string; onQuery: (value: string) => void;
  selected: string; onSelect: (id: string) => void;
  onOpen: (id: string, seq: number) => void; refreshNonce: number; onNotify: (s: string) => void;
};

export function ProjectLinesView({ query, onQuery, selected, onSelect, onOpen, refreshNonce, onNotify }: Props) {
  const [input, setInput] = useState(query);
  const [items, setItems] = useState<ProjectLine[]>([]);
  const [data, setData] = useState<ProjectHandoff | null>(null);
  const [note, setNote] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [version, setVersion] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setError('');
    setLoading(true);
    setData(null);
    void (async () => {
      try {
        const { items: list } = await fetchProjectLines(query, signal);
        if (signal.aborted) return;
        setItems(list);
        const current = list.find((p) => p.project_id === selected) ?? list[0];
        if (!current) return;
        const result = await fetchHandoff(current.project_id, query, signal);
        if (signal.aborted) return;
        setData(result);
        setNote(result.project.note ?? '');
      } catch (e) {
        if (!signal.aborted) setError(e instanceof Error ? e.message : '项目主线读取失败');
      } finally {
        if (!signal.aborted) setLoading(false);
      }
    })();
    return () => controller.abort();
  }, [query, selected, refreshNonce, version]);

  function search(value: string) {
    setInput(value);
    onQuery(value.trim());
    onSelect('');
  }

  async function save(clear: boolean) {
    if (!data) return;
    setSaving(true);
    try {
      await setProjectFocus(clear ? '' : data.project.project_id,
        data.project.kind === 'topic' ? data.project.title : '', note.trim());
      onNotify(clear ? '已取消默认接力' : '已保存为默认接力主线');
      onSelect(data.project.project_id);
      setVersion((v) => v + 1);
    } catch (e) {
      onNotify(e instanceof Error ? e.message : '保存失败');
    } finally {
      setSaving(false);
    }
  }

  function excerpt(label: string, ev?: HandoffExcerpt | null) {
    if (!ev) return null;
    return <button type="button" className="pl-excerpt" onClick={() => onOpen(ev.session_id, ev.seq)}>
      <span>{label} · #{ev.seq} <ArrowUpRight size={12} /></span><span>{ev.text}</span>
    </button>;
  }

  const latest = data?.timeline[0];
  return <section className="pl-layout" aria-label="项目主线">
    <aside className="pl-sidebar">
      <form onSubmit={(e) => { e.preventDefault(); search(input); }}>
        <input value={input} onChange={(e) => setInput(e.target.value)} maxLength={96}
          placeholder="输入主题，跨会话查找" aria-label="搜索项目主题" />
        {query && <button type="button" aria-label="返回全部主线" onClick={() => search('')}><X size={14} /></button>}
        <button type="submit" aria-label="查找主线"><Search size={15} /></button>
      </form>
      <div className="pl-side-label">{query ? '主题检索' : '工作区与关联会话'} · {items.length}</div>
      <div className="pl-list">
        {items.map((item) => <button key={item.project_id} type="button" className="pl-item"
          aria-pressed={item.project_id === data?.project.project_id} disabled={saving}
          onClick={() => onSelect(item.project_id)}>
          <strong>{item.active && <Pin size={13} />} {item.title}</strong>
          <small>{item.agents.map(agent).join(' / ')} · {item.session_count} 场</small>
          <small title={item.location}>{item.location || kind[item.kind]}</small>
        </button>)}
      </div>
    </aside>
    <main className="pl-body" key={data?.project.project_id ?? 'empty'}>
      {error ? <div role="alert">{error} <button type="button" className="btn" onClick={() => setVersion(v => v + 1)}>重试</button></div>
        : loading ? <p role="status">正在整理会话记录…</p>
        : !data ? <p>{query ? '没有匹配的会话，试试更短的关键词。' : '还没有可关联的会话。同步记录或输入主题查找。'}</p>
        : <div className="pl-content">
          <header>
            <div>
              <div className="pl-meta">{kind[data.project.kind]} · {data.project.session_count} 场 · {data.project.agents.map(agent).join(' / ')}</div>
              <h2>{data.project.title}</h2>
              <div className="pl-meta">最近记录 {time(data.project.updated_at)}（北京时间）</div>
            </div>
            <button type="button" className="btn" disabled={!latest} onClick={async () => {
              try {
                await navigator.clipboard.writeText(data.handoff);
                onNotify('已复制交接内容和来源引用');
              } catch {
                onNotify('剪贴板不可用，可展开下方交接文本手动复制');
              }
            }}><Copy size={13} />复制交接</button>
          </header>
          {latest ? <section className="pl-brief">
            <h3>上次做到哪了</h3>
            {data.origin?.ref !== latest.request.ref && excerpt('最初需求', data.origin)}
            {excerpt('继续前的回复 · 待核实', latest.previous)}
            {excerpt('最近要求', latest.request)}
            {latest.reply ? excerpt('最近回复 · 待核实', latest.reply)
              : <p>最近要求之后还没收录助手回复，进度待核实。</p>}
            {data.test_evidence && <button type="button" className="btn btn-sm"
              onClick={() => onOpen(data.test_evidence!.session_id, data.test_evidence!.seq)}>
              最近一条测试摘要 · {data.test_evidence.text} · #{data.test_evidence.seq} ↗
            </button>}
            <details><summary>查看交接文本与引用</summary><pre>{data.handoff}</pre></details>
            <textarea value={note} rows={2} maxLength={600} aria-label="交接备注"
              placeholder="补充下一步、已有结论或需要避开的方案…" onChange={(e) => setNote(e.target.value)} />
            <div className="pl-actions">
              <button type="button" disabled={saving} className="btn btn-primary" onClick={() => void save(false)}>
                <Pin size={13} />{data.project.active ? '更新交接备注' : '设为默认接力'}
              </button>
              {data.project.active && <button type="button" className="btn" disabled={saving}
                onClick={() => void save(true)}>取消默认</button>}
              <small>新会话未指定工作区时，说“继续”会引用默认主线。</small>
            </div>
          </section> : <p>没有可用于交接的有效对话。</p>}
          <section>
            <h3>经验线索 · {data.lessons.length}</h3>
            {!data.lessons.length ? <small>没有找到同一目标先失败、后成功的明确记录。</small>
              : <><small>按同一工具和目标关联。修复原因需回看原始记录。</small>
                {data.lessons.map((l) => <div className="pl-pair" key={l.session_id + l.success_seq}>
                  <span>{l.tool} · {time(l.timestamp)}</span>
                  <button className="btn" onClick={() => onOpen(l.session_id, l.failure_seq)}>#{l.failure_seq} {l.problem} ↗</button>
                  {l.edit_seqs?.map(seq => <button type="button" key={seq} className="btn btn-sm"
                    onClick={() => onOpen(l.session_id, seq)}>期间改动 #{seq} ↗</button>)}
                  <span>→</span>
                  <button className="btn" onClick={() => onOpen(l.session_id, l.success_seq)}>#{l.success_seq} {l.result} ↗</button>
                </div>)}</>}
          </section>
          <section>
            <h3>会话历程 · 最近 {data.timeline.length} 场</h3>
            {data.timeline.map((c) => <details key={c.session_id} className="pl-node">
              <summary><span>{time(c.updated_at)} · {agent(c.agent)}</span>{c.title}</summary>
              {c.first.seq !== c.request.seq && excerpt('开头', c.first)}
              {excerpt('用户', c.request)}{excerpt('助手', c.reply)}
            </details>)}
          </section>
        </div>}
    </main>
  </section>;
}
