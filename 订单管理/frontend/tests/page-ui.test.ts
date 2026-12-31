// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import { createPinia, setActivePinia } from 'pinia';
import AppLayout from '../src/layouts/AppLayout.vue';
import OrdersView from '../src/views/OrdersView.vue';
import ApprovalsView from '../src/views/ApprovalsView.vue';
import ChatView from '../src/views/ChatView.vue';

const backend = vi.hoisted(() => ({ orders: vi.fn(), order: vi.fn(), tickets: vi.fn(), ticket: vi.fn(), answerStream: vi.fn(), resumeStream: vi.fn(), conversations: vi.fn(), conversation: vi.fn() }));
vi.mock('../src/api', () => ({ api: backend }));
vi.mock('../src/stores/auth', () => ({ auth: { user: { id: 'admin-1', name: '测试管理员', role: 'admin' } }, logout: vi.fn(), logoutWithServer: vi.fn() }));
vi.mock('../src/stores/notice', () => ({ notify: vi.fn(), showError: vi.fn() }));

// 数据只供测试组件的接口边界使用，运行时仍访问真实后端。
const order = { id: 'order-1', order_no: 'ORDER-001', customer_id: 'customer-1', customer_name: '测试客户', phone: '13800000000', address: '测试地址', items: [{ sku: 'sku-1', name: '测试商品', quantity: 1, price_cents: 900 }], total_cents: 900, status: 'paid', created_at: '2026-11-30T01:00:00Z', tracking_no: null };
const ticket = { id: 'ticket-1', code: 'TICKET-001', order_id: null, customer_id: 'customer-1', customer_name: '测试客户', question: '核对订单', status: 'pending_review', version: 3, created_at: '2026-11-30T01:00:00Z', events: [] };
const wrappers: VueWrapper[] = [];
beforeEach(() => {
  vi.clearAllMocks();
  setActivePinia(createPinia());
  backend.conversations.mockResolvedValue([]);
  backend.orders.mockResolvedValue({ item: [{ id: order.id, order: order.order_no, username: "customer-account", role: "customer", money: "9.00", status: "paid" }], total: 10, page: 1, page_size: 8 });
  backend.order.mockResolvedValue(order);
  backend.tickets.mockResolvedValue([ticket]);
  backend.ticket.mockResolvedValue(ticket);
  backend.answerStream.mockResolvedValue({ route: 'answer', message: '后端返回的订单答复' });
});
afterEach(() => { wrappers.splice(0).forEach(wrapper => wrapper.unmount()); });

describe('迁移后的页面操作', () => {
  it('订单搜索和翻页保留当前后端的 order 参数', async () => {
    const wrapper = mount(OrdersView); wrappers.push(wrapper); await flushPromises();
    expect(wrapper.text()).toContain('ORDER-001');
    expect(wrapper.text()).toContain('customer-account');
    await wrapper.get('input[placeholder="请输入订单号"]').setValue('keyword');
    await wrapper.get('form').trigger('submit'); await flushPromises();
    expect(backend.orders).toHaveBeenLastCalledWith({ order: 'keyword', status: '', page: 1, page_size: 8 });
    const next = wrapper.findAll('.n-pagination-item').find(button => button.text() === '2');
    expect(next).toBeDefined(); await next!.trigger('click'); await flushPromises();
    expect(backend.orders).toHaveBeenLastCalledWith({ order: 'keyword', status: '', page: 2, page_size: 8 });
  });
  it('用转人工编号和状态查询工单，并显示后端问题和空状态', async () => {
    const wrapper = mount(ApprovalsView); wrappers.push(wrapper);
    await flushPromises();
    expect(backend.tickets).toHaveBeenCalledExactlyOnceWith({ ticket_id: '', status: '' });
    expect(wrapper.text()).toContain(ticket.code);
    const id = 'abcdef0123456789abcdef0123456789';
    await wrapper.get('input').setValue('TKT-' + id.toUpperCase());
    await wrapper.get('form').trigger('submit'); await flushPromises();
    expect(backend.tickets).toHaveBeenLastCalledWith({ ticket_id: id, status: '' });
    expect(wrapper.text()).toContain(ticket.question);
    backend.tickets.mockResolvedValueOnce([]);
    await wrapper.get('input').setValue('missing');
    await wrapper.get('form').trigger('submit'); await flushPromises();
    expect(backend.tickets).toHaveBeenLastCalledWith({ ticket_id: 'missing', status: '' });
    expect(wrapper.text()).toContain('未查到可查看的工单');
    expect(wrapper.find('.n-alert').exists()).toBe(false);
    expect(wrapper.text()).not.toContain(ticket.question);
  });
  it('客服发送输入并显示后端答复', async () => {
    const wrapper = mount(ChatView); wrappers.push(wrapper); await flushPromises();
    await wrapper.get('textarea[aria-label="输入你的问题"]').setValue('订单什么时候发货');
    await wrapper.get('form').trigger('submit'); await flushPromises();
    expect(backend.answerStream).toHaveBeenCalledExactlyOnceWith(
      { message: '订单什么时候发货', history: [], conversation_id: null }, expect.any(Function), expect.any(AbortSignal),
    );
    expect(wrapper.text()).toContain('后端返回的订单答复');
    expect(wrapper.get('.answer-card').attributes('aria-busy')).toBe('false');
  });
  it('卡片先显示增量内容，完整回答后才开放转人工', async () => {
    let finish!: (value: unknown) => void;
    backend.answerStream.mockImplementation((_payload, onEvent) => {
      onEvent({ type: 'delta', content: '正在核实订单。' });
      return new Promise(resolve => { finish = resolve; });
    });
    const wrapper = mount(ChatView); wrappers.push(wrapper); await flushPromises();
    await wrapper.get('textarea[aria-label="输入你的问题"]').setValue('请帮我核实订单');
    await wrapper.get('form').trigger('submit'); await flushPromises();
    expect(wrapper.get('.answer-card').text()).toContain('正在核实订单。');
    expect(wrapper.get('.answer-card').attributes('aria-busy')).toBe('true');
    expect(wrapper.find('.transfer-button').exists()).toBe(false);
    finish({ route: 'transfer', message: '订单需要人工核实。', order_id: null });
    await flushPromises();
    expect(wrapper.get('.answer-card').attributes('aria-busy')).toBe('false');
    expect(wrapper.get('.transfer-button').text()).toBe('转人工客服');
  });
  it('展开导航后点击目标菜单可以收起侧栏', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: { template: '<div />' } }, { path: '/orders', component: { template: '<div />' } }, { path: '/chat', component: { template: '<div />' } }, { path: '/approvals', component: { template: '<div />' } }] });
    await router.push('/orders');
    const wrapper = mount(AppLayout, { global: { plugins: [router] } }); wrappers.push(wrapper); await flushPromises();
    const toggle = wrapper.get('button[aria-label="展开菜单"]');
    await toggle.trigger('click');
    expect(toggle.attributes('aria-expanded')).toBe('true');
    await wrapper.get('nav a[href="/chat"]').trigger('click'); await flushPromises();
    expect(toggle.attributes('aria-expanded')).toBe('false');
  });

  it('售后草稿暂停时展示只读订单号、禁用普通输入，微调描述确认后渲染工单卡片', async () => {
    const draft = { draft_id: 'draft-100', order_id: 'order-1', order_no: 'ORDER-001', question: '初始售后原因草稿' };
    const createdTicket = { ...ticket, code: 'TKT-HITL-001', order_id: 'order-1', question: '用户修改后的售后原因' };
    backend.answerStream.mockResolvedValueOnce({
      approval_required: true,
      conversation_id: 'conv-hitl-1',
      title: '申请售后',
      draft,
    });
    backend.resumeStream.mockResolvedValueOnce({
      route: 'answer',
      order_id: 'order-1',
      conversation_id: 'conv-hitl-1',
      title: '申请售后',
      message: '已为你提交订单 ORDER-001 的售后申请（工单编号：TKT-HITL-001）。',
      ticket: createdTicket,
    });

    const wrapper = mount(ChatView); wrappers.push(wrapper); await flushPromises();
    await wrapper.get('textarea[aria-label="输入你的问题"]').setValue('帮我为这笔订单申请售后');
    await wrapper.get('form.chat-composer').trigger('submit'); await flushPromises();

    // 展示只读订单号与待确认草稿编辑框，且底部聊天输入框被禁用
    expect(wrapper.text()).toContain('ORDER-001');
    expect((wrapper.get('textarea[aria-label="输入你的问题"]').element as HTMLTextAreaElement).disabled).toBe(true);

    const draftInput = wrapper.get('textarea[aria-label="售后问题描述草稿"]');
    expect((draftInput.element as HTMLTextAreaElement).value).toBe('初始售后原因草稿');
    await draftInput.setValue('用户修改后的售后原因');
    await wrapper.get('button[data-testid="confirm-draft-btn"]').trigger('click');
    await flushPromises();

    expect(backend.resumeStream).toHaveBeenCalledExactlyOnceWith(
      {
        conversation_id: 'conv-hitl-1',
        draft_id: 'draft-100',
        action: 'confirm',
        question: '用户修改后的售后原因',
      },
      expect.any(Function),
      expect.any(AbortSignal),
    );
    expect(wrapper.text()).toContain('TKT-HITL-001');
    expect((wrapper.get('textarea[aria-label="输入你的问题"]').element as HTMLTextAreaElement).disabled).toBe(false);
  });

  it('发送完消息收到回答后输入框自动恢复焦点，无需鼠标重新点击即可继续输入', async () => {
    let finishStream!: (value: unknown) => void;
    backend.answerStream.mockImplementationOnce(
      () => new Promise(resolve => { finishStream = resolve; }),
    );
    const wrapper = mount(ChatView, { attachTo: document.body });
    wrappers.push(wrapper);
    await flushPromises();
    const textarea = wrapper.get('textarea[aria-label="输入你的问题"]').element as HTMLTextAreaElement;
    textarea.focus();
    expect(document.activeElement).toBe(textarea);

    await wrapper.get('textarea[aria-label="输入你的问题"]').setValue('订单什么时候发货');
    await wrapper.get('form.chat-composer').trigger('submit');
    await flushPromises();

    // 流式生成期间输入框被设为 disabled，焦点离开输入框（模拟真实浏览器禁用时失焦）
    expect(textarea.disabled).toBe(true);
    (wrapper.get('button').element as HTMLElement).focus();
    expect(document.activeElement).not.toBe(textarea);

    // 流式回答完成、解除 disabled 后，应自动调用 focus() 将光标还给输入框
    finishStream({ route: 'answer', message: '订单预计今日发出', order_id: null });
    await flushPromises();
    await new Promise(resolve => setTimeout(resolve, 20));
    expect(textarea.disabled).toBe(false);
    expect(document.activeElement).toBe(textarea);
  });
});
