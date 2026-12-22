// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createPinia } from 'pinia';
import ChatView from '../src/views/ChatView.vue';
import { auth } from '../src/stores/auth';
import { renderMarkdown } from '../src/utils/markdown';

const backend = vi.hoisted(() => ({
  orders: vi.fn(),
  answerStream: vi.fn(),
  transfer: vi.fn(),
  conversations: vi.fn(),
  conversation: vi.fn(),
}));

vi.mock('../src/api', () => ({ api: backend }));
vi.mock('../src/stores/auth', async () => {
  const { reactive } = await import('vue');
  return { auth: reactive({ user: null }), logout: vi.fn(), logoutWithServer: vi.fn() };
});
vi.mock('../src/stores/notice', () => ({ notify: vi.fn(), showError: vi.fn() }));

let wrapper: VueWrapper | undefined;

describe('Markdown 渲染与 XSS 安全净化', () => {
  it('正确渲染标题、加粗、列表、行内代码、代码块与单换行', () => {
    const html = renderMarkdown(
      [
        '### 售后说明',
        '订单 **ORD-1001** 已进入 `已发货` 状态。',
        '第一行\n第二行',
        '- 七天无理由退货',
        '- 支持上门取件',
        '',
        '```json',
        '{"status": "shipped"}',
        '```',
      ].join('\n'),
    );

    const container = document.createElement('div');
    container.innerHTML = html;

    expect(container.querySelector('h3')?.textContent).toBe('售后说明');
    expect(container.querySelector('strong')?.textContent).toBe('ORD-1001');
    expect(container.querySelector('code')?.textContent).toBe('已发货');
    expect(container.querySelectorAll('li')).toHaveLength(2);
    expect(container.querySelector('pre code')?.textContent).toContain('"status": "shipped"');
    expect(container.querySelector('br')).not.toBeNull();
  });

  it('支持 GFM 表格排版', () => {
    const html = renderMarkdown(
      [
        '| 状态 | 数量 | 总金额 |',
        '| --- | --- | --- |',
        '| 已发货 | 2 | ¥223.00 |',
      ].join('\n'),
    );

    const container = document.createElement('div');
    container.innerHTML = html;

    expect(container.querySelector('table')).not.toBeNull();
    expect(Array.from(container.querySelectorAll('th')).map((el) => el.textContent)).toEqual([
      '状态',
      '数量',
      '总金额',
    ]);
    expect(Array.from(container.querySelectorAll('td')).map((el) => el.textContent)).toEqual([
      '已发货',
      '2',
      '¥223.00',
    ]);
  });

  it('为外链自动添加 target="_blank" 与 rel="noopener noreferrer"', () => {
    const html = renderMarkdown('查看[帮助中心](https://example.com/help)或 https://example.com/faq');
    const container = document.createElement('div');
    container.innerHTML = html;

    const links = Array.from(container.querySelectorAll('a'));
    expect(links).toHaveLength(2);
    for (const link of links) {
      expect(link.getAttribute('target')).toBe('_blank');
      expect(link.getAttribute('rel')).toBe('noopener noreferrer');
    }
  });

  it('流式输出阶段平滑闭合未结束的围栏代码块', () => {
    const html = renderMarkdown('正在生成示例：\n```python\nprint("ok")', true);
    const container = document.createElement('div');
    container.innerHTML = html;

    expect(container.querySelector('pre code')?.textContent).toContain('print("ok")');
  });

  it('彻底拦截 script、img onerror、svg onload 等 HTML/XSS 注入', () => {
    const payload = [
      '<script>window.__xss = 1</script>',
      '<img src="x" onerror="alert(1)">',
      '<svg onload="alert(2)"></svg>',
    ].join('\n');

    const html = renderMarkdown(payload);
    const container = document.createElement('div');
    container.innerHTML = html;

    expect(container.querySelector('script')).toBeNull();
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('svg')).toBeNull();
    expect(html.toLowerCase()).not.toContain('<script');
    expect(html.toLowerCase()).not.toContain('<img');
  });

  it('拦截 javascript: 与 data: 危险协议链接', () => {
    const html = renderMarkdown(
      '[点我领奖](javascript:alert(1)) 与 [恶意数据](data:text/html,<script>alert(1)</script>)',
    );
    const container = document.createElement('div');
    container.innerHTML = html;

    // 危险协议绝不能被渲染成可点击的 <a> 链接，且不含可执行脚本节点
    expect(container.querySelectorAll('a')).toHaveLength(0);
    expect(container.querySelector('script')).toBeNull();
  });
});

describe('ChatView 集成流式 Markdown 渲染', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    auth.user = {
      id: 'u-1',
      username: 'alice',
      name: '测试客户',
      role: 'customer',
      tenant_id: 'shop_01',
    };
    backend.orders.mockResolvedValue({ item: [], total: 0, page: 1, page_size: 100 });
    backend.conversations.mockResolvedValue([]);
  });

  afterEach(() => {
    wrapper?.unmount();
    wrapper = undefined;
  });

  it('AI 回复渲染 Markdown 表格与加粗并净化恶意脚本，用户消息保持纯文本', async () => {
    backend.answerStream.mockResolvedValue({
      route: 'answer',
      order_id: null,
      message: [
        '您的**订单汇总**如下：',
        '',
        '| 订单号 | 状态 |',
        '| --- | --- |',
        '| ORD-1 | 已发货 |',
        '',
        '<img src=x onerror=alert(1)>',
      ].join('\n'),
    });

    wrapper = mount(ChatView, { global: { plugins: [createPinia()] } });
    await flushPromises();

    await wrapper.get('textarea[aria-label="输入你的问题"]').setValue('**我的**订单 <script>x</script>');
    await wrapper.get('form.chat-composer').trigger('submit');
    await flushPromises();

    // 用户气泡保持纯文本，不解析 Markdown 或 HTML
    const userBubble = wrapper.get('.message.user .message-bubble');
    expect(userBubble.text()).toContain('**我的**订单 <script>x</script>');
    expect(userBubble.find('strong').exists()).toBe(false);

    // AI 卡片正确渲染 Markdown 富文本且无可执行注入节点
    const answerBody = wrapper.get('.message.assistant .markdown-body');
    expect(answerBody.find('strong').text()).toBe('订单汇总');
    expect(answerBody.find('table').exists()).toBe(true);
    expect(answerBody.find('td').text()).toBe('ORD-1');
    expect(answerBody.find('img').exists()).toBe(false);
    expect(answerBody.find('script').exists()).toBe(false);
  });
});
