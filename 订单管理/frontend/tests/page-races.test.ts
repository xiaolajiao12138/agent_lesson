import { describe, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import ts from 'typescript';
import { computed, reactive, ref, toRefs } from 'vue';

// 测试真正的 SFC script setup，注入外部 API 和生命周期，重现网络响应先后颠倒。
function loadScript(view: string, expose: string[], overrides: Record<string, unknown>) {
  const source = readFileSync(new URL(`../src/views/${view}.vue`, import.meta.url), 'utf8');
  const script = source.match(/<script setup lang="ts">([\s\S]*?)<\/script>/)![1]!.replace(/^import [\s\S]*?;$/gm, '');
  const text = ts.transpileModule(`${script}\nreturn { ${expose.join(', ')} };`, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.None } }).outputText;
  const chat = reactive({
    messages: [] as unknown[], input: '', busy: false, restoring: false,
    conversationId: null, title: '新对话', conversations: [],
    newConversation() { this.messages = []; this.input = ''; this.busy = false; },
  });
  const bindings = { ref, computed, useChatStore: () => chat, storeToRefs: toRefs, onMounted: () => {}, onUnmounted: () => {}, onBeforeUnmount: () => {}, onActivated: () => {}, onDeactivated: () => {}, nextTick: async () => {}, notify: () => {}, showError: () => {}, auth: { user: { id: 'test-customer' } }, ...overrides };
  return new Function(...Object.keys(bindings), text)(...Object.values(bindings));
}
function deferred<T>() { let resolve!: (value: T) => void; const promise = new Promise<T>(done => { resolve = done; }); return { promise, resolve }; }
const ticket = (id: string) => ({ id, code: id, question: id, order_id: null, customer_id: 'test-customer', customer_name: '客户', status: 'pending_review', version: 1, events: [], created_at: new Date().toISOString() });

function memoryStorage() { const data = new Map<string, string>(); return { getItem: (key: string) => data.get(key) || null, setItem: (key: string, value: string) => data.set(key, value), removeItem: (key: string) => data.delete(key), data }; }

describe('页面异步请求边界', () => {
  it('先发出的查询迟到时保留最新工单', async () => {
    const pending = deferred<unknown>();
    const api = { tickets: ({ ticket_id }: { ticket_id?: string }) => ticket_id === 'A' ? pending.promise : Promise.resolve([ticket(ticket_id || '')]) };
    const page = loadScript('ApprovalsView', ['q', 'selected', 'load'], { api });
    page.q.value = 'A';
    const first = page.load();
    page.q.value = 'B';
    await page.load();
    pending.resolve([ticket('A')]);
    await first;
    expect(page.selected.value.id).toBe('B');
  });
  it('新对话忽略前一个会话的迟到模型回复', async () => {
    vi.stubGlobal('localStorage', memoryStorage());
    const pending = deferred<unknown>();
    const page = loadScript('ChatView', ['messages', 'send', 'resetChat', 'busy'], { api: { answerStream: () => pending.promise } });
    const sending = page.send('旧会话问题');
    page.resetChat();
    pending.resolve({ route: 'answer', message: '旧会话回复' }); await sending;
    expect(page.messages.value).toEqual([]);
    expect(page.busy.value).toBe(false);
    vi.unstubAllGlobals();
  });
  it('切换账号后，旧请求的回复不能写回原页面', async () => {
    const storage = memoryStorage(); vi.stubGlobal('localStorage', storage);
    const pending = deferred<unknown>();
    const auth = reactive({ user: { id: 'alice' } });
    const page = loadScript('ChatView', ['send', 'messages'], { auth, api: { answerStream: () => pending.promise } });
    const sending = page.send('Alice 的问题');
    auth.user = { id: 'bob' };
    pending.resolve({ route: 'answer', message: 'Alice 的回复' }); await sending;
    expect(page.messages.value.map((item: { role: string }) => item.role)).toEqual(['user']);
    vi.unstubAllGlobals();
  });
  it('旧订单列表响应不能覆盖最新一页', async () => {
    const first = deferred<unknown>(), second = deferred<unknown>();
    const page = loadScript('OrdersView', ['result', 'load'], { api: { orders: ({ page }: { page: number }) => page === 1 ? first.promise : second.promise } });
    const a = page.load(1), b = page.load(2);
    second.resolve({ item: [], page: 2 }); await b;
    first.resolve({ item: [], page: 1 }); await a;
    expect(page.result.value.page).toBe(2);
  });
});
