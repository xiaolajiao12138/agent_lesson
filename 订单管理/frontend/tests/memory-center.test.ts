// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import ChatView from '../src/views/ChatView.vue';
import MemoryDrawer from '../src/components/MemoryDrawer.vue';
import { useMemoryStore } from '../src/stores/memory';
import type { User, UserMemoryItem } from '../src/types';

const backend = vi.hoisted(() => ({
  orders: vi.fn(),
  conversations: vi.fn(),
  conversation: vi.fn(),
  answerStream: vi.fn(),
  resumeStream: vi.fn(),
  memories: vi.fn(),
  updateMemorySetting: vi.fn(),
  createMemory: vi.fn(),
  updateMemory: vi.fn(),
  deleteMemory: vi.fn(),
  clearMemories: vi.fn(),
}));

const mockAuth = vi.hoisted(() => ({
  user: {
    id: 'u-customer-01',
    tenant_id: 'shop_01',
    username: 'customer',
    name: '测试客户小李',
    role: 'customer' as const,
  } as User | null,
}));

vi.mock('../src/api', () => ({ api: backend }));
vi.mock('../src/stores/auth', () => ({
  auth: mockAuth,
  logout: vi.fn(),
  logoutWithServer: vi.fn(),
}));
vi.mock('../src/stores/notice', () => ({
  notify: vi.fn(),
  showError: vi.fn(),
}));

const sampleItem: UserMemoryItem = {
  id: 'mem-1',
  memory_type: 'order_query_preference',
  memory_type_label: '订单查询偏好',
  memory_key: 'order_default_status',
  memory_value: { status: 'pending_payment' },
  display_text: '默认查询待付款订单',
  source: 'user_message',
  source_label: '对话自动提取',
  source_conversation_id: 'conv-1',
  version: 1,
  created_at: '2026-12-31T08:00:00Z',
  updated_at: '2026-12-31T08:05:00Z',
};

const wrappers: VueWrapper[] = [];

beforeEach(() => {
  vi.clearAllMocks();
  setActivePinia(createPinia());
  mockAuth.user = {
    id: 'u-customer-01',
    tenant_id: 'shop_01',
    username: 'customer',
    name: '测试客户小李',
    role: 'customer',
  };
  backend.conversations.mockResolvedValue([]);
  backend.orders.mockResolvedValue({ item: [], total: 0, page: 1, page_size: 100 });
  backend.memories.mockResolvedValue({
    memory_enabled: true,
    items: [sampleItem],
  });
});

afterEach(() => {
  wrappers.splice(0).forEach((w) => w.unmount());
});

describe('前端用户记忆管理中心与聊天联动', () => {
  it('从聊天页打开我的记忆抽屉，正常展示记忆列表、类型、来源与开关状态', async () => {
    const wrapper = mount(ChatView);
    wrappers.push(wrapper);
    await flushPromises();

    await wrapper.get('button[data-testid="open-memory-drawer-btn"]').trigger('click');
    await flushPromises();

    expect(backend.memories).toHaveBeenCalledTimes(1);
    expect(wrapper.text()).toContain('我的记忆');
    expect(wrapper.text()).toContain('已保存 1 条记忆');
    expect(wrapper.text()).toContain('订单查询偏好');
    expect(wrapper.text()).toContain('对话自动提取');
    expect(wrapper.text()).toContain('默认查询待付款订单');
  });

  it('支持新增记忆、编辑记忆、删除单条记忆以及带二次确认的清空全部记忆', async () => {
    const createdStyle: UserMemoryItem = {
      id: 'mem-2',
      memory_type: 'response_style',
      memory_type_label: '回复风格',
      memory_key: 'response_style',
      memory_value: { style: 'concise' },
      display_text: '尽量简洁地回答问题，减少多余解释',
      source: 'manual',
      source_label: '手动设置',
      source_conversation_id: null,
      version: 1,
      created_at: '2026-12-31T08:10:00Z',
      updated_at: '2026-12-31T08:10:00Z',
    };
    const updatedOrderMem: UserMemoryItem = {
      ...sampleItem,
      memory_value: { status: 'paid' },
      display_text: '默认查询待发货订单',
      source: 'manual',
      source_label: '手动设置',
      version: 2,
    };

    backend.createMemory.mockResolvedValueOnce(createdStyle);
    backend.updateMemory.mockResolvedValueOnce(updatedOrderMem);
    backend.deleteMemory.mockResolvedValueOnce(null);
    backend.clearMemories.mockResolvedValueOnce({ deleted_count: 1 });

    const wrapper = mount(MemoryDrawer);
    wrappers.push(wrapper);
    await flushPromises();

    // 1. 新增记忆
    await wrapper.get('button[data-testid="open-create-memory-btn"]').trigger('click');
    expect(wrapper.find('[data-testid="memory-editor-card"]').exists()).toBe(true);
    await wrapper.get('button[data-testid="save-memory-btn"]').trigger('click');
    await flushPromises();
    expect(backend.createMemory).toHaveBeenCalledTimes(1);
    expect(wrapper.text()).toContain('尽量简洁地回答问题');
    expect(wrapper.get('[data-testid="memory-count-text"]').text()).toContain('2');

    // 2. 编辑记忆（携带乐观锁 version）
    await wrapper.get('button[data-testid="edit-memory-order_default_status"]').trigger('click');
    await wrapper.get('button[data-testid="save-memory-btn"]').trigger('click');
    await flushPromises();
    expect(backend.updateMemory).toHaveBeenCalledWith('mem-1', {
      memory_value: { status: 'pending_payment' },
      version: 1,
    });
    expect(wrapper.text()).toContain('默认查询待发货订单');

    // 3. 删除单条记忆
    await wrapper.get('button[data-testid="delete-memory-response_style"]').trigger('click');
    await flushPromises();
    expect(backend.deleteMemory).toHaveBeenCalledWith('mem-2');
    expect(wrapper.get('[data-testid="memory-count-text"]').text()).toContain('1');

    // 4. 清空全部记忆：必须经过二次确认弹窗
    await wrapper.get('button[data-testid="open-clear-memories-btn"]').trigger('click');
    expect(wrapper.find('[data-testid="clear-confirm-dialog"]').exists()).toBe(true);
    await wrapper.get('button[data-testid="cancel-clear-memories-btn"]').trigger('click');
    expect(backend.clearMemories).not.toHaveBeenCalled();

    await wrapper.get('button[data-testid="open-clear-memories-btn"]').trigger('click');
    await wrapper.get('button[data-testid="confirm-clear-memories-btn"]').trigger('click');
    await flushPromises();
    expect(backend.clearMemories).toHaveBeenCalledWith(true);
    expect(wrapper.text()).toContain('暂未保存任何长期偏好记忆');
  });

  it('关闭与重新开启长期记忆开关时保留已有记忆记录', async () => {
    backend.updateMemorySetting
      .mockResolvedValueOnce({ memory_enabled: false, updated_at: '2026-12-31T09:00:00Z' })
      .mockResolvedValueOnce({ memory_enabled: true, updated_at: '2026-12-31T09:01:00Z' });

    const wrapper = mount(MemoryDrawer);
    wrappers.push(wrapper);
    await flushPromises();

    await wrapper.get('[data-testid="memory-enable-switch"]').trigger('click');
    await flushPromises();
    expect(backend.updateMemorySetting).toHaveBeenCalledWith({ memory_enabled: false });
    expect(wrapper.text()).toContain('已关闭：暂停自动提取与注入长期偏好');
    // 关闭后已保存的记忆卡片仍然保留
    expect(wrapper.text()).toContain('默认查询待付款订单');

    await wrapper.get('[data-testid="memory-enable-switch"]').trigger('click');
    await flushPromises();
    expect(backend.updateMemorySetting).toHaveBeenLastCalledWith({ memory_enabled: true });
    expect(wrapper.text()).toContain('开启中');
  });

  it('切换账号后立即清空上一位用户的长期记忆缓存，且接口报错时展示重试提示', async () => {
    const store = useMemoryStore();
    await store.load(mockAuth.user);
    expect(store.items).toHaveLength(1);

    // 切换到另一位管理员账号时，ensureUser 立即清空原客户缓存
    store.ensureUser({
      id: 'u-admin-01',
      tenant_id: 'shop_01',
      username: 'admin',
      name: '管理员',
      role: 'admin',
    });
    expect(store.items).toEqual([]);

    // 模拟记忆接口异常：展示错误 Alert，点击重试后恢复
    backend.memories.mockRejectedValueOnce(new Error('记忆服务网络超时'));
    const wrapper = mount(MemoryDrawer);
    wrappers.push(wrapper);
    await flushPromises();
    expect(wrapper.get('[data-testid="memory-error-alert"]').text()).toContain('记忆服务网络超时');

    backend.memories.mockResolvedValueOnce({ memory_enabled: true, items: [sampleItem] });
    await wrapper.get('[data-testid="refresh-memories-btn"]').trigger('click');
    await flushPromises();
    expect(wrapper.find('[data-testid="memory-error-alert"]').exists()).toBe(false);
    expect(wrapper.text()).toContain('默认查询待付款订单');
  });

  it('聊天发送自然语言消息后自动同步最新记忆，且原有 HITL 售后确认卡片不受影响', async () => {
    backend.memories
      .mockResolvedValueOnce({ memory_enabled: true, items: [] })
      .mockResolvedValueOnce({ memory_enabled: true, items: [sampleItem] });
    backend.answerStream
      .mockResolvedValueOnce({
        route: 'answer',
        message: '好的，已经记住默认查询待付款订单。',
        order_id: null,
      })
      .mockResolvedValueOnce({
        approval_required: true,
        conversation_id: 'conv-hitl-mem',
        title: '售后确认',
        draft: {
          draft_id: 'd-mem-1',
          order_id: 'order-1',
          order_no: 'NO-001',
          question: '外包装破损申请售后',
        },
      });

    const wrapper = mount(ChatView);
    wrappers.push(wrapper);
    await flushPromises();

    // 打开记忆中心（初始 0 条）
    await wrapper.get('button[data-testid="open-memory-drawer-btn"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="memory-count-text"]').text()).toContain('0');

    // 在聊天框发送自然语言保存记忆，回答完成后抽屉自动同步出新保存的 1 条记忆
    await wrapper
      .get('textarea[aria-label="输入你的问题"]')
      .setValue('以后查询订单默认只展示待付款订单，请记住');
    await wrapper.get('form.chat-composer').trigger('submit');
    await flushPromises();
    expect(backend.memories).toHaveBeenCalledTimes(2);
    expect(wrapper.text()).toContain('默认查询待付款订单');

    // 关闭抽屉，继续触发 HITL 售后草稿确认卡片，验证原有功能完好无损
    await wrapper.get('button[data-testid="close-memory-drawer-btn"]').trigger('click');
    await wrapper.get('textarea[aria-label="输入你的问题"]').setValue('帮我给 NO-001 申请售后');
    await wrapper.get('form.chat-composer').trigger('submit');
    await flushPromises();
    expect(wrapper.text()).toContain('待确认售后工单草稿');
    expect(wrapper.text()).toContain('NO-001');
  });
});
