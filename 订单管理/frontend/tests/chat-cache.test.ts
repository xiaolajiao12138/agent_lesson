// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import { createPinia } from 'pinia';
import AppLayout from '../src/layouts/AppLayout.vue';
import ChatView from '../src/views/ChatView.vue';
import { auth } from '../src/stores/auth';
import type { ChatAnswer } from '../src/types';
import type { AnswerStreamEvent } from '../src/utils/answerStream';

const backend = vi.hoisted(() => ({
  orders: vi.fn(), answerStream: vi.fn(), transfer: vi.fn(), conversations: vi.fn(), conversation: vi.fn(),
}));
vi.mock('../src/api', () => ({ api: backend }));
vi.mock('../src/stores/auth', async () => {
  const { reactive } = await import('vue');
  return { auth: reactive({ user: null }), logout: vi.fn(), logoutWithServer: vi.fn() };
});
vi.mock('../src/stores/notice', () => ({ notify: vi.fn(), showError: vi.fn() }));

const customer = {
  id: 'alice', username: 'alice', name: '客户甲', role: 'customer' as const, tenant_id: 'shop-1',
};
let wrapper: VueWrapper | undefined;

async function openChat() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      {
        path: '/', component: AppLayout, children: [
          { path: 'chat', name: 'chat', component: ChatView, meta: { title: '智能客服' } },
          { path: 'orders', component: { template: '<p>订单页面</p>' } },
        ],
      },
      { path: '/login', component: { template: '<p>登录页面</p>' } },
    ],
  });
  await router.push('/chat');
  await router.isReady();
  wrapper = mount({ template: '<RouterView />' }, { global: { plugins: [createPinia(), router] } });
  await flushPromises();
  return { router, page: wrapper };
}

async function send(page: VueWrapper, question = '查询我的订单') {
  await page.get('textarea[aria-label="输入你的问题"]').setValue(question);
  await page.get('form.chat-composer').trigger('submit');
  await flushPromises();
}

beforeEach(() => {
  vi.resetAllMocks();
  auth.user = { ...customer };
  backend.orders.mockResolvedValue({ item: [], total: 0, page: 1, page_size: 100 });
  backend.conversations.mockResolvedValue([]);
  backend.answerStream.mockResolvedValue({ route: 'answer', message: '订单查询结果', order_id: null });
});
afterEach(() => {
  wrapper?.unmount();
  wrapper = undefined;
});

describe('聊天页 KeepAlive 缓存', () => {
  it('下一次提问发送服务端创建的会话编号', async () => {
    backend.answerStream.mockImplementationOnce((_payload, onEvent) => {
      onEvent({ type: 'conversation', id: 'chat-1', title: '订单咨询' });
      return Promise.resolve({
        route: 'answer', message: '已查询', order_id: null, conversation_id: 'chat-1', title: '订单咨询',
      });
    });
    const { page } = await openChat();
    await send(page);
    await send(page, '继续');
    expect(backend.answerStream.mock.calls[1]?.[0].conversation_id).toBe('chat-1');
  });
  it('切换页面后保留消息、草稿和滚动位置，后续问题仍携带历史', async () => {
    const { router, page } = await openChat();
    await send(page);
    await page.get('textarea[aria-label="输入你的问题"]').setValue('未发送的草稿');
    const scroller = page.get('.message-list').element as HTMLElement;
    scroller.scrollTop = 120;

    await router.push('/orders'); await flushPromises();
    expect(page.text()).toContain('订单页面');
    expect(page.find('.chat-panel').exists()).toBe(false);
    await router.push('/chat'); await flushPromises();

    expect(page.text()).toContain('查询我的订单');
    expect(page.text()).toContain('订单查询结果');
    expect((page.get('textarea[aria-label="输入你的问题"]').element as HTMLTextAreaElement).value)
      .toBe('未发送的草稿');
    expect((page.get('.message-list').element as HTMLElement).scrollTop).toBe(120);
    expect(backend.orders).toHaveBeenCalledOnce();

    await send(page, '继续查询');
    expect(backend.answerStream.mock.calls[1]?.[0]).toEqual({
      message: '继续查询',
      conversation_id: null,
      history: [
        { role: 'user', content: '查询我的订单' },
        { role: 'assistant', content: '订单查询结果' },
      ],
    });
  });

  it('切页后继续接收流式回答，返回时显示完整结果', async () => {
    let finish!: (answer: ChatAnswer) => void;
    let receive!: (event: AnswerStreamEvent) => void;
    let signal!: AbortSignal;
    backend.answerStream.mockImplementation((_payload, onEvent, requestSignal) => {
      receive = onEvent;
      signal = requestSignal;
      receive({ type: 'delta', content: '正在查询' });
      return new Promise(resolve => { finish = resolve; });
    });
    const { router, page } = await openChat();
    await send(page);
    await router.push('/orders'); await flushPromises();
    expect(signal.aborted).toBe(false);
    receive({ type: 'delta', content: '，查询完成。' });
    finish({ route: 'answer', message: '正在查询，查询完成。', order_id: null });
    await flushPromises();
    await router.push('/chat'); await flushPromises();
    expect(page.get('.answer-card').text()).toContain('正在查询，查询完成。');
    expect(page.get('.answer-card').attributes('aria-busy')).toBe('false');
    expect(backend.answerStream).toHaveBeenCalledOnce();
  });

  it('同账号换租户后清空旧缓存', async () => {
    const { router, page } = await openChat();
    await send(page);
    await router.push('/orders'); await flushPromises();
    auth.user = { ...customer, tenant_id: 'shop-2' };
    await flushPromises();
    await router.push('/chat'); await flushPromises();
    expect(page.text()).not.toContain('订单查询结果');
    expect(page.findAll('.message')).toHaveLength(0);
    expect(backend.orders).toHaveBeenCalledTimes(2);
  });

  it('退出登录后重新登录同一账号也不复用旧记录', async () => {
    const { router, page } = await openChat();
    await send(page);
    expect(backend.orders).toHaveBeenCalledTimes(1);
    auth.user = null;
    await router.push('/login'); await flushPromises();
    // 退出瞬间销毁缓存但不重建子页面，绝不额外发起无权限的 orders 请求
    expect(backend.orders).toHaveBeenCalledTimes(1);
    auth.user = { ...customer };
    await router.push('/chat'); await flushPromises();
    expect(page.findAll('.message')).toHaveLength(0);
    expect(page.text()).not.toContain('订单查询结果');
  });

  it('缓存期间切换账号会取消旧请求，迟到回答不能写入新页面', async () => {
    let finish!: (answer: ChatAnswer) => void;
    let signal!: AbortSignal;
    backend.answerStream.mockImplementationOnce((_payload, _onEvent, requestSignal) => {
      signal = requestSignal;
      return new Promise(resolve => { finish = resolve; });
    });
    const { router, page } = await openChat();
    await send(page);
    await router.push('/orders'); await flushPromises();
    auth.user = { ...customer, id: 'bob', username: 'bob', name: '客户乙' };
    await flushPromises();
    expect(signal.aborted).toBe(true);
    finish({ route: 'answer', message: '客户甲的迟到回答', order_id: null });
    await flushPromises();
    await router.push('/chat'); await flushPromises();
    expect(page.findAll('.message')).toHaveLength(0);
    expect(page.text()).not.toContain('客户甲的迟到回答');
    expect(page.text()).toContain('客户乙');
  });

  it('切页时关闭转人工弹窗，返回后仍保留聊天记录', async () => {
    backend.answerStream.mockResolvedValue({
      route: 'transfer', message: '请转人工核实', order_id: null,
    });
    const { router, page } = await openChat();
    await send(page);
    await page.get('.transfer-button').trigger('click'); await flushPromises();
    expect(page.findComponent({ name: 'Modal' }).exists()).toBe(true);
    await router.push('/orders'); await flushPromises();
    await router.push('/chat'); await flushPromises();
    expect(page.findComponent({ name: 'Modal' }).exists()).toBe(false);
    expect(page.text()).toContain('请转人工核实');
  });
});
