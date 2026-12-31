// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import ChatView from '../src/views/ChatView.vue';
import { useChatStore } from '../src/stores/chat';
import { showError } from '../src/stores/notice';
import type { AnswerStreamEvent } from '../src/utils/answerStream';
import type { ChatStreamOutcome, ConversationDetail, User } from '../src/types';

const backend = vi.hoisted(() => ({
  orders: vi.fn(),
  conversations: vi.fn(),
  conversation: vi.fn(),
  answerStream: vi.fn(),
  pauseAnswer: vi.fn(),
  continueStream: vi.fn(),
  stopAnswer: vi.fn(),
  resumeStream: vi.fn(),
  memories: vi.fn(),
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

const wrappers: VueWrapper[] = [];

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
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
  backend.memories.mockResolvedValue({ memory_enabled: true, items: [] });
});

afterEach(() => {
  wrappers.splice(0).forEach((w) => w.unmount());
});

describe('用户主动暂停、继续与停止回答前端交互', () => {
  it('首字出现前即可点击暂停：先走控制接口而不直接 abort 原流，落盘 paused 后锁定当前输入并支持继续回答与 reset_delta 替换', async () => {
    let resolveFirstStream!: (outcome: ChatStreamOutcome) => void;
    let capturedSignal: AbortSignal | undefined;

    backend.answerStream.mockImplementationOnce(
      (
        _payload: unknown,
        onEvent: (event: AnswerStreamEvent) => void,
        signal?: AbortSignal,
      ) => {
        capturedSignal = signal;
        // 开局立即下发 conversation + request_id，但尚未产出任何 delta 正文（思考期首字前）
        onEvent({
          type: 'conversation',
          id: 'conv-pause-1',
          title: '查询全部订单状态',
          request_id: 'req-pause-1',
        });
        onEvent({ type: 'status', message: '正在处理你的问题' });
        return new Promise<ChatStreamOutcome>((resolve) => {
          resolveFirstStream = resolve;
        });
      },
    );

    backend.pauseAnswer.mockResolvedValueOnce({
      status: 'pausing',
      conversation_id: 'conv-pause-1',
      request_id: 'req-pause-1',
      pause_version: 1,
      partial_text: '',
    });

    const wrapper = mount(ChatView);
    wrappers.push(wrapper);
    await flushPromises();

    await wrapper
      .get('textarea[aria-label="输入你的问题"]')
      .setValue('帮我查询所有订单，逐笔说明当前状态和建议下一步操作');
    await wrapper.get('form.chat-composer').trigger('submit');
    await flushPromises();

    // 1. 首字出现前：页面即展示“暂停”和“停止回答”按钮
    const pauseBtn = wrapper.get('button[data-testid="pause-answer-btn"]');
    expect(pauseBtn.text()).toContain('暂停');
    expect(wrapper.find('button[data-testid="stop-answer-btn"]').exists()).toBe(true);

    // 2. 点击暂停：必须调用独立控制接口 api.pauseAnswer，且绝对不能直接 abort 原 SSE 连接
    await pauseBtn.trigger('click');
    expect(backend.pauseAnswer).toHaveBeenCalledWith({
      conversation_id: 'conv-pause-1',
      request_id: 'req-pause-1',
    });
    expect(capturedSignal?.aborted).toBe(false);
    expect(wrapper.text()).toContain('正在等待安全暂停点');

    // 3. 后端到达安全检查点下发 SSE 终态 paused
    resolveFirstStream({
      paused: true,
      conversation_id: 'conv-pause-1',
      title: '查询全部订单状态',
      request_id: 'req-pause-1',
      pause_version: 1,
      status: 'PAUSED',
      question: '帮我查询所有订单，逐笔说明当前状态和建议下一步操作',
      partial_text: '半截草稿旧片段',
      can_continue: true,
      can_stop: true,
    });
    await flushPromises();

    expect(wrapper.text()).toContain('已暂停');
    expect(wrapper.text()).toContain('半截草稿旧片段');
    expect(wrapper.find('button[data-testid="continue-answer-btn"]').exists()).toBe(true);
    // 已暂停状态下锁定当前会话普通输入框
    expect(
      (wrapper.get('textarea[aria-label="输入你的问题"]').element as HTMLTextAreaElement).disabled,
    ).toBe(true);

    // 4. 点击“继续回答”：复用原用户问题与原回答卡片（不新增重复用户气泡），并响应 reset_delta 整体替换未完成片段
    backend.continueStream.mockImplementationOnce(
      async (_payload: unknown, onEvent: (event: AnswerStreamEvent) => void) => {
        onEvent({
          type: 'conversation',
          id: 'conv-pause-1',
          title: '查询全部订单状态',
          request_id: 'req-pause-1',
        });
        onEvent({ type: 'reset_delta', message: '正在重新生成本段回答' });
        onEvent({ type: 'delta', content: '订单 NO-001 待发货，完整重新生成的建议。' });
        return {
          route: 'answer',
          message: '订单 NO-001 待发货，完整重新生成的建议。',
          order_id: 'order-1',
          conversation_id: 'conv-pause-1',
          title: '查询全部订单状态',
        };
      },
    );

    await wrapper.get('button[data-testid="continue-answer-btn"]').trigger('click');
    await flushPromises();

    expect(backend.continueStream).toHaveBeenCalledWith(
      {
        conversation_id: 'conv-pause-1',
        request_id: 'req-pause-1',
        pause_version: 1,
      },
      expect.any(Function),
      expect.any(AbortSignal),
    );
    expect(wrapper.findAll('.message.user')).toHaveLength(1);
    expect(wrapper.findAll('.message.assistant')).toHaveLength(1);
    expect(wrapper.text()).not.toContain('半截草稿旧片段');
    expect(wrapper.text()).toContain('订单 NO-001 待发货，完整重新生成的建议。');
    expect(wrapper.find('button[data-testid="continue-answer-btn"]').exists()).toBe(false);
  });

  it('支持刷新页面恢复已暂停卡片、点击停止保留已有文字并解锁新提问，以及切换账号清空暂停状态', async () => {
    const pausedDetail: ConversationDetail = {
      id: 'conv-restored-1',
      title: '刷新恢复暂停会话',
      created_at: '2026-12-31T10:00:00Z',
      updated_at: '2026-12-31T10:01:00Z',
      messages: [
        {
          id: 101,
          role: 'user',
          message: '帮我分析退货规则',
          content: { role: 'user', content: '帮我分析退货规则' },
          status: 'pending',
          created_at: '2026-12-31T10:00:00Z',
        },
      ],
      pending_draft: null,
      draft_status: null,
      can_cancel: false,
      paused_turn: {
        request_id: 'req-restored-1',
        pause_version: 2,
        status: 'PAUSED',
        question: '帮我分析退货规则',
        partial_text: '刷新前已生成的半段说明',
        can_continue: true,
        can_stop: true,
      },
    };

    const ownerKey = JSON.stringify(['shop_01', 'u-customer-01']);
    sessionStorage.setItem(`order-management:current-conversation:${ownerKey}`, 'conv-restored-1');
    backend.conversations.mockResolvedValueOnce([
      {
        id: 'conv-restored-1',
        title: '刷新恢复暂停会话',
        created_at: '2026-12-31T10:00:00Z',
        updated_at: '2026-12-31T10:01:00Z',
      },
    ]);
    backend.conversation.mockResolvedValueOnce(pausedDetail);

    const wrapper = mount(ChatView);
    wrappers.push(wrapper);
    await flushPromises();

    // 1. 刷新后自动恢复原暂停卡片与按钮
    expect(wrapper.text()).toContain('刷新前已生成的半段说明');
    expect(wrapper.text()).toContain('已暂停');
    expect(wrapper.find('button[data-testid="continue-answer-btn"]').exists()).toBe(true);

    // 2. 点击“停止回答”：保留已有文字标记“已停止”，清除暂停锁，允许发送新问题
    backend.stopAnswer.mockResolvedValueOnce({
      status: 'stopped',
      conversation_id: 'conv-restored-1',
      request_id: 'req-restored-1',
      pause_version: 2,
      partial_text: '刷新前已生成的半段说明',
    });

    await wrapper.get('button[data-testid="stop-answer-btn"]').trigger('click');
    await flushPromises();

    expect(backend.stopAnswer).toHaveBeenCalledWith({
      conversation_id: 'conv-restored-1',
      request_id: 'req-restored-1',
    });
    expect(wrapper.text()).toContain('已停止');
    expect(wrapper.text()).toContain('刷新前已生成的半段说明');
    expect(
      (wrapper.get('textarea[aria-label="输入你的问题"]').element as HTMLTextAreaElement).disabled,
    ).toBe(false);

    // 3. 切换账号时立即清空 chatStore.pausedTurn 防止跨账号残留
    const chatStore = useChatStore();
    chatStore.setPausedTurn({
      request_id: 'req-other',
      pause_version: 1,
      status: 'PAUSED',
      question: '旧账号问题',
      partial_text: '旧账号内容',
      can_continue: true,
      can_stop: true,
    });
    backend.conversations.mockResolvedValueOnce([]);
    await chatStore.initialize({
      id: 'u-admin-01',
      tenant_id: 'shop_01',
      username: 'admin',
      name: '管理员',
      role: 'admin',
    });
    expect(chatStore.pausedTurn).toBeNull();
  });

  it('检查点缺失 RECOVERY_REQUIRED 时隐藏继续按钮仅允许安全停止，且暂停控制接口报错时回滚按钮状态并重新对账', async () => {
    const missingCpDetail: ConversationDetail = {
      id: 'conv-missing-cp',
      title: '快照丢失会话',
      created_at: '2026-12-31T11:00:00Z',
      updated_at: '2026-12-31T11:01:00Z',
      messages: [],
      pending_draft: null,
      draft_status: null,
      can_cancel: false,
      paused_turn: {
        request_id: 'req-missing-1',
        pause_version: 1,
        status: 'RECOVERY_REQUIRED',
        question: '原问题',
        partial_text: '丢失快照前的内容',
        can_continue: false,
        can_stop: true,
      },
    };

    const wrapper = mount(ChatView);
    wrappers.push(wrapper);
    await flushPromises();

    const chatStore = useChatStore();
    chatStore.restore(missingCpDetail);
    await flushPromises();

    // 快照缺失时明确提示原因，隐藏“继续回答”，保留“停止回答”提供安全退出路径
    expect(wrapper.text()).toContain('暂停快照缺失');
    expect(wrapper.text()).toContain('恢复快照已缺失或失效');
    expect(wrapper.find('button[data-testid="continue-answer-btn"]').exists()).toBe(false);
    expect(wrapper.find('button[data-testid="stop-answer-btn"]').exists()).toBe(true);

    // 点击“新对话”可随时开启全新会话，不受原暂停会话阻塞
    const newChatBtn = wrapper.findAll('button').find((b) => b.text().includes('新对话'))!;
    await newChatBtn.trigger('click');
    await flushPromises();
    expect(chatStore.pausedTurn).toBeNull();

    // 验证暂停控制接口返回 409 错误时的异常提示与状态恢复
    let finishStream!: (v: ChatStreamOutcome) => void;
    backend.answerStream.mockImplementationOnce(
      (_p: unknown, onEvent: (e: AnswerStreamEvent) => void) => {
        onEvent({
          type: 'conversation',
          id: 'conv-err-pause',
          title: '暂停异常测试',
          request_id: 'req-err-1',
        });
        return new Promise<ChatStreamOutcome>((resolve) => {
          finishStream = resolve;
        });
      },
    );
    backend.pauseAnswer.mockRejectedValueOnce(new Error('当前回答已完成，无法暂停'));
    backend.conversation.mockResolvedValueOnce({
      id: 'conv-err-pause',
      title: '暂停异常测试',
      created_at: '2026-12-31T11:05:00Z',
      updated_at: '2026-12-31T11:05:00Z',
      messages: [],
      pending_draft: null,
      draft_status: null,
      can_cancel: false,
      paused_turn: null,
    });

    await wrapper.get('textarea[aria-label="输入你的问题"]').setValue('测试暂停报错处理');
    await wrapper.get('form.chat-composer').trigger('submit');
    await flushPromises();

    await wrapper.get('button[data-testid="pause-answer-btn"]').trigger('click');
    await flushPromises();
    expect(showError).toHaveBeenCalled();

    finishStream({
      route: 'answer',
      message: '正常完成收尾',
      order_id: null,
      conversation_id: 'conv-err-pause',
      title: '暂停异常测试',
    });
    await flushPromises();
  });
});
