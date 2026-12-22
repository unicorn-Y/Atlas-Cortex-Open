// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { SyncStatusTrigger, useSyncStatus } from './SyncStatusPanel';

it('clears stale success after failed fetch and recovers without reopening the page', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const node = document.createElement('div');
  const root = createRoot(node);
  const recent = Date.now() / 1000;
  const payload = (at:number, running=true) => Response.json({
    items: [{source_agent:'codex',last_success_at:recent},{source_agent:'antigravity',last_success_at:at}],
    notices: [], runtime: {mode:'hub',daemon_running:running},
  });
  const fetch = vi.fn().mockResolvedValueOnce(payload(recent))
    .mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce(payload(recent - 300))
    .mockResolvedValueOnce(payload(recent, false))
    .mockResolvedValueOnce(payload(recent));
  vi.stubGlobal('fetch',fetch);
  function Probe({n}:{n:number}) {
    const {data} = useSyncStatus(true,n,'http://local');
    return <SyncStatusTrigger data={data} open={false} onToggle={() => {}} />;
  }
  try {
    for (const [n,label] of ['本机采集正常','同步状态不可用','采集状态过期','后台同步已停止','本机采集正常'].entries()) {
      await act(async () => { root.render(<Probe n={n} />); });
      expect(node.textContent).toContain(label);
    }
  } finally {
    await act(async () => root.unmount());
    vi.unstubAllGlobals();
  }
});
