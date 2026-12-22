// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { LiveSessionsView } from './LiveSessionsView';

it('opens a late search match and pages back without reusing the search anchor', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div');
  const root = createRoot(host);
  const requests: URL[] = [];
  vi.stubGlobal('fetch', async (url: string) => {
    const u = new URL(url, 'http://local');
    if (u.pathname.endsWith('/sessions')) return Response.json({ total: 0, items: [] });
    requests.push(u);
    const offset = u.searchParams.has('around_seq') ? 2900 : Number(u.searchParams.get('offset'));
    return Response.json({ ok: true, session: {
      session_id: 'codex:abc', source_agent: 'codex', title: 'Example', event_count: 4000,
      turn_count: 20, tool_call_count: 0, offset, has_more: true, redacted_count: 0,
      started_at: 1, updated_at: 2, raw_meta: {}, workspace: 'proj', tokens_in: 0, tokens_out: 0,
      events: [{ id: 1, role: 'user', event_type: 'message', text_content: 'original', seq: offset + 100,
        timestamp: 2, file_paths: [] }],
    } });
  });
  try {
    await act(async () => {
      root.render(<LiveSessionsView agentStats={[]} selectedSessionId="codex:abc" highlightedSeq={3000}
        onSelectSession={() => undefined} onRequestSync={async () => undefined} syncing={false} refreshNonce={1} />);
    });
    expect(requests[0].searchParams.get('around_seq')).toBe('3000');
    expect(host.querySelector('#live-ev-3000')).toBeTruthy();
    const prev = Array.from(host.querySelectorAll('button')).find((e) => e.textContent === '上一段');
    await act(async () => { prev!.click(); });
    expect(requests.at(-1)?.searchParams.get('offset')).toBe('2700');
    expect(requests.at(-1)?.searchParams.has('around_seq')).toBe(false);
    expect(host.querySelector('#live-ev-2800')).toBeTruthy();
  } finally {
    await act(async () => root.unmount());
    vi.unstubAllGlobals();
  }
});
