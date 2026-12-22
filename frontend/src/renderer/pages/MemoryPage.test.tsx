// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';
import { QuietNoticeBar, QuietNoticeRow } from '../components/cortex/QuietNoticeBar';
import { HabitsView } from '../components/cortex/HabitsView';
import { WorldStateView } from '../components/cortex/WorldStateView';
import { JournalView } from '../components/cortex/JournalView';
import { renderToStaticMarkup } from 'react-dom/server';
import MemoryPage from './MemoryPage';

const noop = () => undefined;

describe('MemoryPage', () => {
  it('renders the Atlas Cortex unified memory tabs and disconnected state', () => {
    const html = renderToStaticMarkup(<MemoryPage apiBaseUrl="http://x" connected onToast={noop} />);
    expect(html).toContain('aria-label="记忆分区"');
    expect(html).toContain('aria-label="搜索全部记忆"');
    for (const label of ['记忆日记', '每日流水', '完整会话', '我的习惯', '旧版档案', '现实档案']) {
      expect(html).toContain(label);
    }
    const offline = renderToStaticMarkup(<MemoryPage apiBaseUrl="http://x" connected={false} onToast={noop} />);
    expect(offline).toContain('记忆服务未连接');
  });
});

function harness(handler: (path: URL, method: string, body: Record<string, unknown>) => unknown) {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('fetch', async (url: string, init: RequestInit = {}) =>
    Response.json(handler(new URL(url, 'http://localhost'), init.method || 'GET', JSON.parse(String(init.body || '{}')))));
  const host = document.createElement('div');
  document.body.appendChild(host);
  const root = createRoot(host);
  return {
    host,
    render: (node: React.ReactNode) => act(async () => root.render(node)),
    click: (label: string) => act(async () => {
      const btn = Array.from(host.querySelectorAll('button')).find(b => b.textContent?.trim() === label);
      expect(btn).toBeTruthy(); btn!.click();
    }),
    close: async () => {await act(async () => root.unmount()); host.remove(); vi.unstubAllGlobals();},
  };
}

it('has no healthy status UI, retries confirmed failure and clears on recovery', async () => {
  expect(renderToStaticMarkup(<QuietNoticeRow busy={false} retry={noop} dismiss={noop}/>)).toBe('');
  let failed = true, retries = 0;
  const h = harness((path, method) => {
    if (path.pathname.endsWith('/retry') && method === 'POST') { failed=false; retries++; }
    return { notices: failed ? [{ key:'hub', reason:'主脑断连', action:'sync' }] : [] };
  });
  try {
    await h.render(<QuietNoticeBar base="" refreshNonce={0} onNotify={noop}/>);
    expect(h.host.textContent).toContain('主脑断连');
    await h.click('立即重试');
    expect(retries).toBe(1);
    expect(h.host.innerHTML).toBe('');
  } finally { await h.close(); }
});

it('preserves world fields when editing aliases and resolves history by exact key', async () => {
  const record = {key:'fixture', name:'笔记本', kind:'device', aliases:['另一台'], summary:'示例', version:2};
  const seen: string[] = [];
  const h = harness((path,method,body) => {
    seen.push(method + ' ' + path.pathname);
    if (method === 'PUT') {
      expect(body).toEqual({key:record.key,name:record.name,kind:record.kind,aliases:record.aliases,summary:record.summary});
      return record;
    }
    return { items:[record] };
  });
  try {
    await h.render(<WorldStateView onNotify={noop}/>);
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 200)); });
    await h.click('版本历史');
    expect(seen).toContain('GET /api/cortex/world-state/fixture/history');
    await h.click('编辑'); await h.click('保存');
    expect(seen).toContain('PUT /api/cortex/world-state');
  } finally { await h.close(); }
});

it('only applies a preview on explicit selection and saves profile locks', async () => {
  const writes: unknown[] = [];
  const h = harness((path,method,body) => {
    if (method !== 'GET') { writes.push([path.pathname,body]); return {results:[{ok:true}]}; }
    if (path.pathname.endsWith('/profile')) return {sections:[{key:'work_patterns',title:'工作',content:'合成资料',locked:false}]};
    if (path.pathname.endsWith('/preview')) return {targets:[{agent:'codex',label:'演示',compiled_markdown:'DEMO',est_tokens:22}]};
    return {items:[], counts:{active:0,total:0,candidate:0,disabled:0},budget:{est_tokens:0,recommended_max_tokens:1200}, targets:[]};
  });
  try {
    await h.render(<HabitsView onEnterLiveSession={noop} onNotify={noop}/>);
    await h.click('活体人物档案 (L2)');
    await act(async () => h.host.querySelector<HTMLInputElement>('input[type=checkbox]')!.click());
    await h.click('保存');
    await h.click('外部总览同步 (≤1200 tok)');
    expect(h.host.textContent).toContain('22 / 1200');
    expect(writes).toEqual([['/api/cortex/profile',{key:'work_patterns',content:'合成资料',locked:true}]]);
    await h.click('同步到 演示');
    expect(writes[1]).toEqual(['/api/cortex/brief/apply',{agents:['codex']}]);
  } finally { await h.close(); }
});

it('journal signals collapse to nothing after the last open item is completed', async () => {
  let done = false;
  const h = harness((path,method,body) => {
    if (method === 'PATCH') {expect(body).toEqual({id:'loop',status:'done'});done=true;return {ok:true};}
    if (path.pathname.endsWith('/open-loops')) return {items:done ? [] : [{id:'loop',text:'合成待办',status:'open'}]};
    if (path.pathname.endsWith('/dreams')) return {items:[]};
    if (path.pathname.endsWith('/journals')) return {entries:[],today:'',journal_count:0,active_days:0};
    return {};
  });
  try {
    await h.render(<JournalView onEnterLiveSession={noop} onOpenDailyRaw={noop} onNotify={noop} refreshNonce={0}/>);
    expect(h.host.textContent).toContain('合成待办');
    expect(h.host.textContent).not.toContain('灵感回响');
    await act(async () => h.host.querySelector<HTMLInputElement>('.cortex-v2-signals input')!.click());
    expect(h.host.querySelector('.cortex-v2-signals')).toBe(null);
  } finally { await h.close(); }
});
