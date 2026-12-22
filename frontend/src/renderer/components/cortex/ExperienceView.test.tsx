// @vitest-environment happy-dom
import { act, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { ExperienceView, type ExperienceState } from './ExperienceView';
import type { Experience } from './cortexApi';

const sample: Experience = {
  id: 'e/1', problem: 'ImportError', environment: 'Python', steps: ['更新依赖'],
  verification: 'pytest', status: 'candidate', occurrences: 3, helpful: 2, unhelpful: 1, updated_at: 123,
  examples: [{ session_id: 'codex:s', agent: 'codex', failure_seq: 3, success_seq: 8,
    edit_seqs: [5], result: '2 passed' }],
};

const onOpen = vi.fn();
const onNotify = vi.fn();
const host = document.createElement('div');
let root: ReturnType<typeof createRoot>;

function Harness() {
  const [state, setState] = useState<ExperienceState>({ query: '', search: '', selected: '', drafts: {} });
  return <ExperienceView state={state} setState={setState} refreshNonce={0} onOpen={onOpen} onNotify={onNotify} />;
}

async function render(fetcher: typeof fetch) {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('fetch', fetcher);
  document.body.append(host);
  root = createRoot(host);
  await act(async () => root.render(<Harness />));
}

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

function button(name: string) {
  const found = Array.from(host.querySelectorAll('button')).find(b =>
    b.getAttribute('aria-label') === name || b.textContent?.includes(name));
  if (!found) throw new Error(name);
  return found;
}

async function click(name: string) {
  await act(async () => { button(name).click(); });
}

async function input(selector: string, value: string) {
  const field = host.querySelector(selector)!;
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(field), 'value')!.set!.call(field, value);
  await act(async () => { field.dispatchEvent(new Event('input', { bubbles: true })); });
}

it('copies a qualified candidate and opens the three evidence types', async () => {
  const writeText = vi.fn();
  vi.stubGlobal('navigator', { clipboard: { writeText } });
  await render(async () => Response.json({ items: [sample] }));
  expect(host.textContent).toContain('记录到后续成功 3 次');
  await click('复制给其他 Agent');
  expect(writeText).toHaveBeenCalledWith(expect.stringContaining('因果未确认'));
  expect(writeText).toHaveBeenCalledWith(expect.stringContaining('cortex:codex:s@5'));
  for (const label of ['失败 #3', '改动 #5', '成功 #8']) await click(label);
  expect(onOpen.mock.calls).toEqual([['codex:s', 3], ['codex:s', 5], ['codex:s', 8]]);
});

it('keeps drafts across searches and failed saves, confirms steps and disables without steps', async () => {
  const puts: unknown[] = [];
  let item = sample;
  await render(async (url, init) => {
    if (init?.method === 'PUT') {
      expect(String(url)).toContain('/experiences/e%2F1');
      const review = JSON.parse(String(init.body));
      puts.push(review);
      if (puts.length === 1) return Response.json({}, { status: 500 });
      item = { ...item, ...review };
      return Response.json({ ok: true });
    }
    expect(init?.method).toBe('POST');
    expect(String(url)).not.toContain('missing');
    return Response.json({ items: JSON.parse(String(init?.body)).query ? [] : [item] });
  });
  await input('textarea', '  ');
  expect(button('确认并保存').disabled).toBe(true);
  await input('textarea', '第一步\n第二步');
  expect(button('停用').disabled).toBe(true);
  await input('input', 'missing');
  await click('搜索');
  expect(host.textContent).toContain('没有匹配');
  await click('查看最近经验');
  await click('确认并保存');
  expect(host.querySelector('textarea')?.value).toBe('第一步\n第二步');
  await click('确认并保存');
  expect(puts[1]).toEqual({ status: 'confirmed', steps: ['第一步', '第二步'] });
  await click('停用');
  expect(puts[2]).toEqual({ status: 'disabled' });
  expect(button('复制给其他 Agent').disabled).toBe(true);
});

it('retries a failed fetch and shows empty state', async () => {
  let fail = true;
  await render(async () => fail ? Response.json({}, { status: 500 }) : Response.json({ items: [] }));
  expect(host.textContent).toContain('经验加载失败');
  fail = false;
  await click('重试');
  expect(host.textContent).toContain('还没有可复验的经验');
});


it('pages beyond the first forty results, keeping diagnostics out of the URL', async () => {
  await render(async (url, init) => {
    expect(String(url)).not.toContain('?');
    const { offset } = JSON.parse(String(init?.body));
    return Response.json({
      items: offset === 40 ? [{ ...sample, id: 'last', problem: 'Last result' }]
        : Array.from({ length: 40 }, (_, i) => ({ ...sample, id: String(i) })), total: 41,
    });
  });
  await click('下一页');
  expect(host.textContent).toContain('Last result');
  await click('上一页');
  expect(host.textContent).toContain('ImportError');
});
