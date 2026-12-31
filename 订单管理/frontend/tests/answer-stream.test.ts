import { describe, expect, it } from 'vitest';
import { consumeAnswerStream, type AnswerStreamEvent } from '../src/utils/answerStream';

function streamOf(text: string, chunkSize = 1) {
  const bytes = new TextEncoder().encode(text);
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (let i = 0; i < bytes.length; i += chunkSize) controller.enqueue(bytes.slice(i, i + chunkSize));
      controller.close();
    },
  });
}

const event = (name: string, data: unknown) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`;

describe('客服流式响应', () => {
  it('先接收服务端会话编号，后续问题可复用同一会话', async () => {
    const received: AnswerStreamEvent[] = [];
    const answer = { route: 'answer', message: '你好', order_id: null, conversation_id: 'chat-1', title: '问候' };
    await consumeAnswerStream(streamOf(
      event('conversation', { id: 'chat-1', title: '问候' }) + event('done', answer),
    ), value => received.push(value));
    expect(received).toEqual([{ type: 'conversation', id: 'chat-1', title: '问候' }]);
  });
  it('中文跨网络分片时不乱码，并区分状态、正文和完成事件', async () => {
    const received: AnswerStreamEvent[] = [];
    const answer = { route: 'transfer', message: '你好，请转人工。', order_id: null };
    const text = event('status', { message: '查询中' }) +
      event('delta', { content: '你好，' }) + event('delta', { content: '请转人工。' }) +
      event('done', answer);
    const result = await consumeAnswerStream(streamOf(text.replace(/\n/g, '\r\n')), value => received.push(value));
    expect(result).toEqual(answer);
    expect(received).toEqual([
      { type: 'status', message: '查询中' },
      { type: 'delta', content: '你好，' },
      { type: 'delta', content: '请转人工。' },
    ]);
  });

  it('中途断开不会把部分文字当作完整回答', async () => {
    await expect(consumeAnswerStream(
      streamOf(event('delta', { content: '部分回答' })), () => {},
    )).rejects.toThrow('回答连接已中断');
  });

  it('服务端错误事件直接显示明确错误', async () => {
    await expect(consumeAnswerStream(
      streamOf(event('error', { code: 502, message: '模型暂不可用' })), () => {},
    )).rejects.toThrow('模型暂不可用');
  });
  it('异常事件数据给出可读错误', async () => {
    await expect(consumeAnswerStream(
      streamOf('event: delta\ndata: invalid-json\n\n'), () => {},
    )).rejects.toThrow('回答数据格式异常');
  });

  it('新对话取消后停止读取旧响应', async () => {
    const controller = new AbortController(); controller.abort();
    await expect(consumeAnswerStream(streamOf(''), () => {}, controller.signal)).rejects.toThrow('请求已取消');
  });

  it('收到人工确认暂停事件 approval_required 时正常返回待确认草稿且不报断流', async () => {
    const received: AnswerStreamEvent[] = [];
    const draft = { draft_id: 'draft-01', order_id: 'mine', order_no: 'NO-001', question: '商品破损申请售后' };
    const result = await consumeAnswerStream(
      streamOf(
        event('conversation', { id: 'chat-hitl', title: '申请售后' }) +
        event('status', { message: '正在核实订单并生成售后草稿' }) +
        event('approval_required', { conversation_id: 'chat-hitl', title: '申请售后', draft }),
      ),
      value => received.push(value),
    );
    expect(result).toEqual({
      approval_required: true,
      conversation_id: 'chat-hitl',
      title: '申请售后',
      draft,
    });
    expect(received).toEqual([
      { type: 'conversation', id: 'chat-hitl', title: '申请售后' },
      { type: 'status', message: '正在核实订单并生成售后草稿' },
    ]);
  });

  it('首帧解析 request_id，并支持 reset_delta 替换通知及 paused / stopped 终态返回', async () => {
    const received: AnswerStreamEvent[] = [];
    const pausedOutcome = await consumeAnswerStream(
      streamOf(
        event('conversation', { id: 'chat-p1', title: '订单分析', request_id: 'req-001' }) +
        event('delta', { content: '半截回答' }) +
        event('paused', {
          conversation_id: 'chat-p1',
          title: '订单分析',
          request_id: 'req-001',
          pause_version: 1,
          status: 'PAUSED',
          question: '帮我分析订单',
          partial_text: '半截回答',
          can_continue: true,
          can_stop: true,
        }),
      ),
      value => received.push(value),
    );
    expect(received).toEqual([
      { type: 'conversation', id: 'chat-p1', title: '订单分析', request_id: 'req-001' },
      { type: 'delta', content: '半截回答' },
    ]);
    expect(pausedOutcome).toEqual({
      paused: true,
      conversation_id: 'chat-p1',
      title: '订单分析',
      request_id: 'req-001',
      pause_version: 1,
      status: 'PAUSED',
      question: '帮我分析订单',
      partial_text: '半截回答',
      can_continue: true,
      can_stop: true,
    });

    const resetEvents: AnswerStreamEvent[] = [];
    const stoppedOutcome = await consumeAnswerStream(
      streamOf(
        event('reset_delta', { message: '正在重新生成本段回答' }) +
        event('delta', { content: '重生成片段' }) +
        event('stopped', {
          conversation_id: 'chat-p1',
          title: '订单分析',
          request_id: 'req-001',
          partial_text: '重生成片段',
        }),
      ),
      value => resetEvents.push(value),
    );
    expect(resetEvents).toEqual([
      { type: 'reset_delta', message: '正在重新生成本段回答' },
      { type: 'delta', content: '重生成片段' },
    ]);
    expect(stoppedOutcome).toEqual({
      stopped: true,
      conversation_id: 'chat-p1',
      title: '订单分析',
      request_id: 'req-001',
      partial_text: '重生成片段',
    });
  });
});
