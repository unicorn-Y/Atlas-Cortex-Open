/** Atlas Cortex unified memory REST client (same-origin `/api/cortex/*`). */

export interface LiveAgentStat {
  source_agent: string;
  sessions: number;
  events: number;
  turns: number;
  tool_calls: number;
  redactions: number;
  latest_at: number | null;
  last_sync_at: number | null;
  source_path: string | null;
  status: string | null;
  last_error: string | null;
}

export interface LiveHealthResponse {
  ok: boolean;
  db_path: string;
  db_size_bytes: number;
  db_size_mb: number;
  totals: {
    sessions: number;
    events: number;
    turns: number;
    tool_calls: number;
    redactions: number;
    earliest_at: number | null;
    latest_at: number | null;
  };
  by_agent: LiveAgentStat[];
}

export interface LiveSessionSummary {
  session_id: string;
  source_agent: string;
  device_id: string;
  native_id: string;
  title: string;
  workspace: string;
  model: string;
  started_at: number;
  updated_at: number;
  turn_count: number;
  event_count: number;
  tool_call_count: number;
  tokens_in: number;
  tokens_out: number;
  redacted_count: number;
  source_path: string;
}

export interface LiveEvent {
  id: number;
  seq: number;
  role: string;
  event_type: string;
  timestamp: number;
  text_content: string;
  tool_name: string;
  tool_args: string;
  tool_output: string;
  file_paths: string[];
  model: string;
  tokens: number;
  is_error: boolean;
  redacted_count: number;
}

export interface LiveSessionDetail extends LiveSessionSummary {
  raw_meta: Record<string, unknown>;
  events: LiveEvent[];
  offset: number;
  has_more: boolean;
}

export interface LiveSearchHit {
  session_id: string;
  event_id: number;
  source_agent: string;
  session_title: string;
  workspace: string;
  seq: number;
  role: string;
  event_type: string;
  timestamp: number;
  tool_name: string;
  text_snippet: string;
  output_snippet: string;
}

export interface LiveSearchResponse {
  ok: boolean;
  query: string;
  elapsed_ms: number;
  total: number;
  hits: LiveSearchHit[];
}

export interface LiveDailyCalendarCell {
  date: string;
  month: string;
  day_num: number;
  weekday: string;
  sessions: number;
  events: number;
  turns: number;
  cumulative_sessions: number;
  agents: string[];
}

export interface LiveDailySessionItem {
  session_id: string;
  source_agent: string;
  device_id: string;
  title: string;
  workspace: string;
  workspace_short: string;
  model: string;
  time_hm: string;
  updated_at: number;
  turn_count: number;
  event_count: number;
  tool_call_count: number;
  redacted_count: number;
}

export interface LiveDailyDayBucket {
  date: string;
  month: string;
  day_num: number;
  weekday: string;
  session_count: number;
  turn_count: number;
  event_count: number;
  tool_call_count: number;
  redactions: number;
  agent_counts: Record<string, number>;
  workspaces: string[];
  sessions: LiveDailySessionItem[];
}

export interface LiveDailyTimelineResponse {
  ok: boolean;
  today: string;
  active_days: number;
  total_sessions: number;
  calendar: LiveDailyCalendarCell[];
  days: LiveDailyDayBucket[];
}

export interface LiveJournalCitation {
  session_id: string;
  agent: string;
  time: string;
  title: string;
}

export interface LiveJournalEntrySummary {
  date: string;
  weekday: string;
  has_journal: boolean;
  title: string;
  preview: string;
  session_count: number;
  turn_count: number;
  agents: string[];
  workspaces: string[];
  updated_at: number;
}

export interface LiveJournalRecord {
  date: string;
  title: string;
  narrative: string;
  detailed_narrative?: string;
  decisions: string[];
  findings: string[];
  open_loops: string[];
  user_notes: string;
  citations: LiveJournalCitation[];
  session_count: number;
  agents: string[];
  model_used: string;
  status: string;
  created_at: number;
  updated_at: number;
}

export interface LiveJournalsOverview {
  ok: boolean;
  today: string;
  journal_count: number;
  active_days: number;
  entries: LiveJournalEntrySummary[];
}

export interface LiveJournalDetailResponse {
  ok: boolean;
  date: string;
  journal: LiveJournalRecord | null;
  markdown_path: string;
  day_activity: LiveDailyDayBucket | null;
}

export interface LiveHabit {
  id: string;
  category: string;
  title: string;
  content: string;
  strength: string;
  scope_agents: string[];
  status: string;
  source: string;
  source_session_id: string;
  source_note: string;
  locked: boolean;
  version: number;
  created_at: number;
  updated_at: number;
}

export interface LiveHabitHistoryItem {
  version: number;
  title: string;
  content: string;
  strength: string;
  reason: string;
  changed_at: number;
}

export interface LiveHabitSyncTarget {
  agent: string;
  label: string;
  path: string;
  exists: boolean;
  has_managed_block: boolean;
  chars?: number;
  est_tokens?: number;
  compiled_markdown?: string;
}

export interface LiveHabitsResponse {
  ok: boolean;
  items: LiveHabit[];
  counts: {
    total: number;
    active: number;
    candidate: number;
    disabled: number;
  };
  budget: {
    chars: number;
    est_tokens: number;
    recommended_max_tokens: number;
  };
  targets: LiveHabitSyncTarget[];
}

let _base = '';

export function setCortexApiBase(apiBaseUrl: string): void {
  _base = apiBaseUrl.replace(/\/$/, '');
}

function apiUrl(path: string): string {
  return `${_base}/api/cortex${path}`;
}

async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  if (!res.ok) {
    let detail = '';
    try {
      const b = (await res.json()) as { detail?: string; error?: string };
      detail = b.detail || b.error || '';
    } catch {
      /* ignore */
    }
    throw new Error(detail ? `HTTP ${res.status}: ${detail}` : `HTTP ${res.status}`);
  }
  return (await res.json()) as T;
}

export async function fetchLiveHealth(): Promise<LiveHealthResponse | null> {
  try {
    const data = await fetchJson<LiveHealthResponse>(apiUrl('/health'));
    return data.ok ? data : null;
  } catch {
    return null;
  }
}

export async function fetchLiveSessions(params: {
  agent?: string;
  q?: string;
  limit?: number;
  offset?: number;
}): Promise<{ total: number; items: LiveSessionSummary[] }> {
  const sp = new URLSearchParams();
  if (params.agent && params.agent !== 'all') sp.set('agent', params.agent);
  if (params.q?.trim()) sp.set('q', params.q.trim());
  sp.set('limit', String(params.limit ?? 120));
  sp.set('offset', String(params.offset ?? 0));
  return fetchJson(apiUrl(`/sessions?${sp.toString()}`));
}

export async function fetchLiveSessionDetail(
  sessionId: string, limit = 200, offset = 0, aroundSeq?: number | null,
): Promise<LiveSessionDetail> {
  const sp = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  if (aroundSeq != null) sp.set('around_seq', String(aroundSeq));
  const data = await fetchJson<{ ok: boolean; session: LiveSessionDetail }>(
    apiUrl(`/sessions/${encodeURIComponent(sessionId)}?${sp}`),
  );
  return data.session;
}

export async function searchLiveEvents(q: string, agent = 'all', limit = 30): Promise<LiveSearchResponse> {
  const sp = new URLSearchParams({ q, limit: String(limit) });
  if (agent && agent !== 'all') sp.set('agent', agent);
  return fetchJson(apiUrl(`/search?${sp.toString()}`));
}

export async function triggerLiveSync(days = 45, maxPerAgent = 120): Promise<LiveHealthResponse | null> {
  const data = await fetchJson<{ ok: boolean; stats?: LiveHealthResponse }>(apiUrl('/sync'), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ days, max_per_agent: maxPerAgent }),
  });
  if (!data.ok) throw new Error('部分来源同步失败');
  return data.stats ?? null;
}

export async function fetchDailyTimeline(params?: {
  agent?: string;
  q?: string;
  days?: number;
}): Promise<LiveDailyTimelineResponse> {
  const sp = new URLSearchParams();
  if (params?.agent && params.agent !== 'all') sp.set('agent', params.agent);
  if (params?.q?.trim()) sp.set('q', params.q.trim());
  sp.set('days', String(params?.days ?? 120));
  return fetchJson(apiUrl(`/timeline/daily?${sp.toString()}`));
}

export async function fetchJournalsOverview(days = 120): Promise<LiveJournalsOverview> {
  return fetchJson(apiUrl(`/journals?days=${days}`));
}

export async function fetchJournalDetail(dateStr: string): Promise<LiveJournalDetailResponse> {
  return fetchJson(apiUrl(`/journals/${encodeURIComponent(dateStr)}`));
}

export async function saveJournal(
  dateStr: string,
  payload: Partial<LiveJournalRecord>,
): Promise<{ ok: boolean; journal: LiveJournalRecord; markdown_path: string }> {
  return fetchJson(apiUrl(`/journals/${encodeURIComponent(dateStr)}`), {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function generateJournalApi(
  dateStr: string,
  config: { base_url?: string; api_key?: string; model?: string },
): Promise<{ ok: boolean; journal: LiveJournalRecord; markdown_path: string }> {
  return fetchJson(apiUrl(`/journals/${encodeURIComponent(dateStr)}/generate`), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(config),
  });
}

export async function fetchHabits(): Promise<LiveHabitsResponse> {
  return fetchJson(apiUrl('/habits'));
}

export async function createHabitApi(payload: {
  category: string;
  title: string;
  content: string;
  strength: string;
  scope_agents: string[];
  locked?: boolean;
}): Promise<{ ok: boolean; habit: LiveHabit }> {
  return fetchJson(apiUrl('/habits'), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function updateHabitApi(
  id: string,
  payload: Partial<LiveHabit> & { reason?: string },
): Promise<{ ok: boolean; habit: LiveHabit }> {
  return fetchJson(apiUrl(`/habits/${encodeURIComponent(id)}`), {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function deleteHabitApi(id: string): Promise<{ ok: boolean }> {
  return fetchJson(apiUrl(`/habits/${encodeURIComponent(id)}`), { method: 'DELETE' });
}

export async function fetchHabitHistory(id: string): Promise<LiveHabitHistoryItem[]> {
  const data = await fetchJson<{ ok: boolean; history: LiveHabitHistoryItem[] }>(
    apiUrl(`/habits/${encodeURIComponent(id)}/history`),
  );
  return data.history;
}

export async function fetchHabitsSyncPreview(): Promise<LiveHabitSyncTarget[]> {
  const data = await fetchJson<{ ok: boolean; targets: LiveHabitSyncTarget[] }>(apiUrl('/habits/sync/preview'));
  return data.targets;
}

export async function applyHabitsSync(agents: string[]): Promise<{
  ok: boolean;
  results: { agent: string; path: string; ok: boolean; backup_path?: string; error?: string }[];
}> {
  return fetchJson(apiUrl('/habits/sync/apply'), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ agents }),
  });
}

export const LIVE_AGENT_LABEL: Record<string, string> = {
  antigravity: '反重力',
  codex: 'Codex',
  zcode: 'ZCode',
  hermes: 'Hermes',
  dsh: 'DSH',
  powershell: '终端',
};

export function formatUnixTs(ts: number | null | undefined): string {
  if (!ts || ts <= 0) return '—';
  const d = new Date(ts * 1000);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function formatShortTs(ts: number | null | undefined): string {
  if (!ts || ts <= 0) return '';
  const d = new Date(ts * 1000);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export interface ProjectLine {
  project_id: string;
  title: string;
  kind: 'topic' | 'workspace' | 'chain';
  location: string;
  updated_at: number;
  session_count: number;
  agents: string[];
  active: boolean;
  note?: string;
}

export interface HandoffExcerpt {
  seq: number;
  session_id: string;
  text: string;
  ref: string;
  timestamp: number;
}

export interface ProjectHandoff {
  project: ProjectLine;
  handoff: string;
  origin?: HandoffExcerpt;
  test_evidence?: Omit<HandoffExcerpt, 'ref'> | null;
  timeline: Array<{
    session_id: string; title: string; agent: string; updated_at: number;
    first: HandoffExcerpt; request: HandoffExcerpt; reply: HandoffExcerpt | null;
    previous: HandoffExcerpt | null;
  }>;
  lessons: Array<{
    session_id: string; tool: string; failure_seq: number; success_seq: number;
    timestamp: number; problem: string; result: string; edit_seqs?: number[];
  }>;
}

export const fetchProjectLines = (q: string, signal: AbortSignal) =>
  fetchJson<{ items: ProjectLine[] }>(apiUrl('/projects?' + new URLSearchParams({ q })), { signal });

export const fetchHandoff = (project_id: string, q: string, signal: AbortSignal) =>
  fetchJson<ProjectHandoff>(apiUrl('/handoff?' + new URLSearchParams({ project_id, q, limit: '60' })), { signal });

export const setProjectFocus = (project_id: string, query: string, note: string) =>
  fetchJson<{ ok: boolean }>(apiUrl('/focus'), {
    method: 'PUT', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ project_id, query, note }),
  });

export interface Experience {
  id: string;
  problem: string;
  environment: string;
  steps: string[];
  verification: string;
  status: 'candidate' | 'confirmed' | 'disabled';
  occurrences: number;
  helpful: number;
  unhelpful: number;
  updated_at: number;
  examples: {
    session_id: string;
    agent: string;
    failure_seq: number;
    success_seq: number;
    edit_seqs: number[];
    result: string;
  }[];
}

export const fetchExperiences = (query: string, signal: AbortSignal, offset = 0) =>
  fetchJson<{ items: Experience[]; total: number }>(apiUrl('/experiences/search'), {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ query, offset }), signal,
  });

export const reviewExperience = (id: string, review: { status: Experience['status']; steps?: string[] }) =>
  fetchJson<{ ok: boolean }>(apiUrl('/experiences/' + encodeURIComponent(id)), {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(review),
  });

export interface WorldEntity {
  key: string; name: string; kind: string; aliases: string[]; summary: string;
  version: number; tier?: string; changed_at?: number;
}
export interface ProfileSection { key: string; title: string; content: string; locked: boolean }
export interface MemoryItem { id: string; text: string; status: string }
export interface QuietNotice { key: string; reason: string; action: 'sync' | 'journal'; day?: string }

export function cortexRequest<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
  return fetchJson<T>(apiUrl(path), {
    method, signal, ...(body === undefined ? {} : {
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    }),
  });
}
