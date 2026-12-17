// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import KnowledgeView from '../src/views/KnowledgeView.vue';
import type { KnowledgeDoc } from '../src/types';

const backend = vi.hoisted(() => ({
  knowledgeList: vi.fn(),
  knowledgeDetail: vi.fn(),
  uploadKnowledge: vi.fn(),
  updateKnowledgeStatus: vi.fn(),
  deleteKnowledge: vi.fn(),
  recallKnowledge: vi.fn(),
}));
const notice = vi.hoisted(() => ({ notify: vi.fn(), showError: vi.fn() }));

vi.mock('../src/api', () => ({ api: backend }));
vi.mock('../src/stores/notice', () => notice);

function makeDoc(overrides: Partial<KnowledgeDoc> = {}): KnowledgeDoc {
  return {
    id: 'kb-001',
    title: '退换货政策',
    file_name: 'policy.md',
    file_size: 2048,
    category: 'after_sales',
    tags: ['退货'],
    content: '七天无理由退货说明',
    status: 'enabled',
    chunk_count: 0,
    index_status: 'processing',
    error_message: null,
    updated_at: '2026-12-17T08:00:00Z',
    updated_by: '管理员李总',
    ...overrides,
  };
}

let wrapper: VueWrapper | null = null;

beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
});

afterEach(() => {
  wrapper?.unmount();
  wrapper = null;
  vi.useRealTimers();
});

describe('知识库异步索引状态展示与自动轮询', () => {
  it('列表存在 processing 文档时自动轮询，变成 ready 后刷新切片数并停止轮询', async () => {
    backend.knowledgeList.mockResolvedValue([makeDoc({ index_status: 'processing', chunk_count: 0 })]);
    backend.knowledgeDetail
      .mockResolvedValueOnce(makeDoc({ index_status: 'processing', chunk_count: 0 }))
      .mockResolvedValueOnce(makeDoc({ index_status: 'ready', chunk_count: 6 }));

    wrapper = mount(KnowledgeView);
    await flushPromises();
    expect(wrapper.text()).toContain('建立索引中…');

    // 第 1 次轮询：仍为 processing，继续安排下一次轮询
    await vi.advanceTimersByTimeAsync(1500);
    await flushPromises();
    expect(backend.knowledgeDetail).toHaveBeenCalledTimes(1);
    expect(wrapper.text()).toContain('建立索引中…');

    // 第 2 次轮询：流转为 ready，更新切片数并弹出完成通知
    await vi.advanceTimersByTimeAsync(1500);
    await flushPromises();
    expect(backend.knowledgeDetail).toHaveBeenCalledTimes(2);
    expect(wrapper.text()).toContain('6 段');
    expect(notice.notify).toHaveBeenCalledWith('文档「退换货政策」索引构建完成（共 6 段切片）');

    // 已无 processing 文档，后续不再发出轮询请求
    await vi.advanceTimersByTimeAsync(4500);
    await flushPromises();
    expect(backend.knowledgeDetail).toHaveBeenCalledTimes(2);
  });

  it('索引流转为 failed 时展示失败标签、错误原因及详情弹窗错误提示', async () => {
    backend.knowledgeList.mockResolvedValue([makeDoc({ index_status: 'processing', chunk_count: 0 })]);
    backend.knowledgeDetail.mockResolvedValueOnce(
      makeDoc({ index_status: 'failed', chunk_count: 0, error_message: '向量服务连接超时' }),
    );

    wrapper = mount(KnowledgeView);
    await flushPromises();

    await vi.advanceTimersByTimeAsync(1500);
    await flushPromises();

    expect(wrapper.text()).toContain('索引失败');
    expect(wrapper.text()).toContain('向量服务连接超时');
    expect(notice.notify).toHaveBeenCalledWith(
      '文档「退换货政策」索引构建失败：向量服务连接超时',
      'error',
    );

    // 打开详情弹窗（NModal 通过 Teleport 挂载到 document.body）可看到完整的错误告警条
    const detailBtn = wrapper.findAll('button').find(btn => btn.text().includes('详情'));
    await detailBtn!.trigger('click');
    await flushPromises();
    expect(document.body.textContent).toContain('后台索引构建失败');
    expect(document.body.textContent).toContain('索引失败');
  });

  it('组件卸载时立即清理轮询定时器，避免后台泄漏请求', async () => {
    backend.knowledgeList.mockResolvedValue([makeDoc({ index_status: 'processing' })]);
    wrapper = mount(KnowledgeView);
    await flushPromises();

    wrapper.unmount();
    wrapper = null;

    await vi.advanceTimersByTimeAsync(5000);
    await flushPromises();
    expect(backend.knowledgeDetail).not.toHaveBeenCalled();
  });
});
