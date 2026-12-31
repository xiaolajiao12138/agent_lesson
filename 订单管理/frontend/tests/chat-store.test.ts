// @vitest-environment happy-dom
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { useChatStore } from '../src/stores/chat';
import type { ConversationDetail } from '../src/types';

const backend = vi.hoisted(() => ({ conversations: vi.fn(), conversation: vi.fn() }));
vi.mock('../src/api', () => ({ api: backend }));

const user = { id: 'alice', tenant_id: 'shop-1', username: 'alice', name: '甲', role: 'customer' as const };
const summary = {
  id: 'conversation-1', title: '订单问题', created_at: '2026-12-04T01:00:00Z', updated_at: '2026-12-04T01:01:00Z',
};
const detail: ConversationDetail = {
  ...summary,
  messages: [
    { id: 1, role: 'system', message: '系统规则', content: {}, status: 'complete', created_at: summary.created_at },
    { id: 2, role: 'user', message: '查询订单', content: {}, status: 'complete', created_at: summary.created_at },
    { id: 3, role: 'assistant', message: '', content: { tool_calls: [] }, status: 'complete', created_at: summary.created_at },
    { id: 4, role: 'tool', message: '{"orders":[]}', content: {}, status: 'complete', created_at: summary.created_at },
    { id: 5, role: 'assistant', message: '请转人工核实', content: { answer: { route: 'transfer', order_id: null } }, status: 'complete', created_at: summary.created_at },
  ],
};

beforeEach(() => {
  vi.resetAllMocks();
  sessionStorage.clear();
  setActivePinia(createPinia());
  backend.conversations.mockResolvedValue([summary]);
  backend.conversation.mockResolvedValue(detail);
});

describe('Pinia 当前对话', () => {
  it('刷新后由会话指针从数据库恢复完整聊天展示', async () => {
    let store = useChatStore();
    await store.initialize(user);
    store.rememberConversation(summary.id, summary.title);
    setActivePinia(createPinia()); // 模拟页面刷新后的全新内存状态。
    store = useChatStore();
    await store.initialize(user);
    expect(store.conversationId).toBe(summary.id);
    expect(store.title).toBe('订单问题');
    expect(store.messages.map(item => item.role)).toEqual(['user', 'assistant']);
    expect(store.messages[1]).toMatchObject({ content: '请转人工核实', route: 'transfer', question: '查询订单' });
    expect(backend.conversation).toHaveBeenCalledWith(summary.id);
    expect([...Array(sessionStorage.length)].map((_, index) => sessionStorage.getItem(sessionStorage.key(index)!)).join(''))
      .not.toContain('查询订单'); // 浏览器只记 ID，正文由服务端保存。
  });

  it('中断回答恢复为错误卡片，不冒充完整回答', () => {
    const store = useChatStore();
    store.restore({
      ...detail, messages: [...detail.messages, {
        id: 6, role: 'assistant', message: '只生成了半句',
        content: { error: '连接中断' }, status: 'interrupted', created_at: summary.created_at,
      }],
    });
    expect(store.messages.at(-1)).toMatchObject({
      content: '只生成了半句', error: true, errorText: '连接中断',
    });
  });

  it('新对话清空当前消息但保留历史列表，退出时清除选择指针', async () => {
    const store = useChatStore();
    await store.initialize(user);
    store.rememberConversation(summary.id, summary.title);
    store.restore(detail);
    store.newConversation();
    expect(store.messages).toEqual([]);
    expect(store.conversationId).toBeNull();
    expect(store.conversations).toHaveLength(1);
    expect(sessionStorage.length).toBe(0);
    store.rememberConversation(summary.id, summary.title);
    store.clear();
    expect(store.owner).toBe('');
    expect(store.conversations).toEqual([]);
    expect(sessionStorage.length).toBe(0);
  });

  it('旧的恢复请求晚到时不能覆盖新对话', async () => {
    let finish!: (detail: ConversationDetail) => void;
    const store = useChatStore();
    await store.initialize(user);
    backend.conversation.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    const loading = store.selectConversation(summary.id);
    store.newConversation();
    finish(detail);
    await loading;
    expect(store.messages).toEqual([]);
    expect(store.conversationId).toBeNull();
  });

  it('切换账号后不恢复原账号的选择和消息', async () => {
    const store = useChatStore();
    await store.initialize(user);
    store.rememberConversation(summary.id, summary.title);
    store.restore(detail);
    backend.conversations.mockResolvedValue([]);
    await store.initialize({ ...user, id: 'bob', username: 'bob' });
    expect(store.messages).toEqual([]);
    expect(store.conversationId).toBeNull();
    expect(store.conversations).toEqual([]);
  });

  it('从会话详情恢复待确认售后草稿与已完成消息中的工单卡片，新建对话时清空本地草稿态', () => {
    const store = useChatStore();
    const ticket = {
      id: 't-1', code: 'TKT-001', order_id: 'mine', customer_id: 'alice', customer_name: '甲',
      question: '退换货', status: 'pending_review' as const, version: 1,
      created_at: summary.created_at, events: [],
    };
    const draft = { draft_id: 'd-1', order_id: 'mine', order_no: 'NO-001', question: '商品破损申请售后' };
    store.restore({
      ...detail,
      messages: [
        ...detail.messages,
        {
          id: 6, role: 'assistant', message: '已提交售后申请',
          content: { answer: { route: 'answer', order_id: 'mine' }, ticket },
          status: 'complete', created_at: summary.created_at,
        },
        {
          id: 7, role: 'user', message: '帮我再给这笔订单申请售后',
          content: { role: 'user', content: '帮我再给这笔订单申请售后' },
          status: 'pending', created_at: summary.created_at,
        },
      ],
      pending_draft: draft,
      draft_status: 'PENDING',
      can_cancel: false,
    });
    expect(store.pendingDraft).toEqual(draft);
    expect(store.draftStatus).toBe('PENDING');
    expect(store.draftQuestion).toBe('商品破损申请售后');
    expect(store.messages.find(m => m.id === '6')?.ticket?.code).toBe('TKT-001');
    expect(store.messages.at(-1)).toMatchObject({ role: 'user', content: '帮我再给这笔订单申请售后' });

    store.newConversation();
    expect(store.pendingDraft).toBeNull();
    expect(store.draftStatus).toBeNull();
    expect(store.draftQuestion).toBe('');
  });
});
