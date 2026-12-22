// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { ProjectLinesView } from './ProjectLinesView';

it('navigates from the handoff to source messages, evidence and default focus', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div');
  const root = createRoot(host);
  const onOpen = vi.fn();
  const onNotify = vi.fn();
  const project = { title: 'Atlas', project_id: 'path-example', kind: 'workspace', session_count: 1,
    agents: ['codex'], note: '', active: false, updated_at: 20 };
  const request = { seq: 21, ref: 'cortex:codex:s@21', text: '接着做', session_id: 'codex:s' };
  const handoff = { project, handoff: '接着做', origin: request,
    timeline: [{ request, first: request, agent: 'codex', title: 'Example', session_id: 'codex:s' }],
    lessons: [{ tool: 'shell', failure_seq: 11, success_seq: 19, session_id: 'codex:s',
      problem: 'AssertionError', result: '2 passed', timestamp: 20 }] };
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    const path = new URL(url, 'http://localhost').pathname;
    if (path.endsWith('/projects')) return Response.json({ items: [project] });
    if (path.endsWith('/focus')) {
      project.active = JSON.parse(String(init.body)).project_id === project.project_id;
      return Response.json({ ok: true });
    }
    return Response.json(handoff);
  });
  const click = async (label: string) => {
    const button = Array.from(host.querySelectorAll('button')).find(b => b.textContent?.includes(label));
    expect(button).toBeTruthy();
    await act(async () => { button!.click(); });
  };
  try {
    await act(async () => root.render(<ProjectLinesView query="" selected="" refreshNonce={0}
      onQuery={vi.fn()} onSelect={vi.fn()} onOpen={onOpen} onNotify={onNotify} />));
    expect(host.textContent).toContain('进度待核实');
    await click('最近要求');
    await click('AssertionError');
    await click('2 passed');
    expect(onOpen.mock.calls).toEqual([['codex:s', 21], ['codex:s', 11], ['codex:s', 19]]);
    await click('设为默认接力');
    expect(host.textContent).toContain('取消默认');
    await click('取消默认');
    expect(onNotify).toHaveBeenCalledWith('已取消默认接力');
  } finally {
    await act(async () => root.unmount());
    vi.unstubAllGlobals();
  }
});
