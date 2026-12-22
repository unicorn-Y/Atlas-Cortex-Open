import { useCallback, useEffect, useState } from 'react';
import { cortexRequest, type QuietNotice } from './cortexApi';

export function QuietNoticeRow({ notice, busy, retry, dismiss }: {
  notice?: QuietNotice; busy: boolean; retry: () => void; dismiss: () => void;
}) {
  if (!notice) return null;
  return <div className="cortex-quiet-notice" role="status">
    <span>{notice.reason}</span>
    <button type="button" disabled={busy} onClick={retry}>{busy ? '重试中…' : '立即重试'}</button>
    <button type="button" onClick={dismiss}>忽略</button>
  </div>;
}

export function QuietNoticeBar({ onNotify, refreshNonce, base }: {
  onNotify: (message: string) => void; refreshNonce: number; base: string;
}) {
  const [notices, setNotices] = useState<QuietNotice[]>([]);
  const [dismissed, setDismissed] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [retryIndex, setRetryIndex] = useState(0);
  const load = useCallback(async (signal: AbortSignal) => {
    try {
      const { notices: rows } = await cortexRequest<{ notices: QuietNotice[] }>('/sync/health', 'GET', undefined, signal);
      if (!signal.aborted) {
        setNotices(rows);
        setDismissed(ids => ids.filter(id => rows.some(row => row.key === id)));
      }
    } catch { /* An unconfirmed fetch error isn't a parser or synchronization failure. */ }
  }, []);
  useEffect(() => {
    const c = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => { await load(c.signal); if (!c.signal.aborted) timer = setTimeout(poll, 30000); };
    void poll();
    return () => { c.abort(); clearTimeout(timer); };
  }, [base, load, refreshNonce, retryIndex]);
  const notice = notices.find(x => !dismissed.includes(x.key));
  async function retry() {
    if (!notice || busy) return;
    setBusy(true);
    try {
      if (notice.action === 'journal' && notice.day)
        await cortexRequest('/journals/' + encodeURIComponent(notice.day) + '/generate', 'POST', {});
      else await cortexRequest('/sync/retry', 'POST', {});
    } catch (e) { onNotify(e instanceof Error ? e.message : '重试失败'); }
    finally { setBusy(false); setRetryIndex(n => n + 1); }
  }
  return <QuietNoticeRow notice={notice} busy={busy} retry={() => void retry()}
    dismiss={() => notice && setDismissed(ids => [...ids, notice.key])} />;
}
