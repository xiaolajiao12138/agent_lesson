import type { ChatAnswer, ChatStreamOutcome } from '../types';
import { ApiError } from './http/axios/axiosTransform';

export type AnswerStreamEvent =
  | { type: 'status'; message: string }
  | { type: 'delta'; content: string }
  | { type: 'reset_delta'; message: string }
  | { type: 'conversation'; id: string; title: string; request_id?: string };

/** 网络分片未必与 SSE 事件或中文字符边界一致，因此需要缓冲和流式解码。 */
export async function consumeAnswerStream(
  stream: ReadableStream<Uint8Array>,
  onEvent: (event: AnswerStreamEvent) => void,
  signal?: AbortSignal,
): Promise<ChatStreamOutcome> {
  const reader = stream.getReader(), decoder = new TextDecoder();
  let buffer = '';
  try {
    while (true) {
      if (signal?.aborted) throw new DOMException('请求已取消', 'AbortError');
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      buffer = buffer.replace(/\r\n/g, '\n');
      let boundary: number;
      while ((boundary = buffer.indexOf('\n\n')) >= 0) {
        const frame = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        const lines = frame.split('\n');
        const type = lines.find(line => line.startsWith('event:'))?.slice(6).trim();
        const raw = lines.filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n');
        if (!raw) continue;
        let data;
        try { data = JSON.parse(raw); }
        catch { throw new Error('回答数据格式异常，请重试'); }
        if (!data || typeof data !== 'object') throw new Error('回答数据格式异常，请重试');
        if (type === 'error') throw new ApiError(data.message || '回答生成失败', data.code || 502);
        if (type === 'status' && typeof data.message === 'string') onEvent({ type, message: data.message });
        if (type === 'reset_delta') {
          onEvent({
            type: 'reset_delta',
            message: typeof data.message === 'string' ? data.message : '正在重新生成本段回答',
          });
        }
        if (type === 'conversation' && typeof data.id === 'string' && typeof data.title === 'string') {
          const convEvent: AnswerStreamEvent = typeof data.request_id === 'string'
            ? { type, id: data.id, title: data.title, request_id: data.request_id }
            : { type, id: data.id, title: data.title };
          onEvent(convEvent);
        }
        if (type === 'delta' && typeof data.content === 'string') onEvent({ type, content: data.content });
        if (type === 'paused') {
          if (typeof data.request_id !== 'string' || typeof data.pause_version !== 'number') {
            throw new Error('暂停状态数据格式错误');
          }
          return {
            paused: true,
            conversation_id: typeof data.conversation_id === 'string' ? data.conversation_id : null,
            title: typeof data.title === 'string' ? data.title : null,
            request_id: data.request_id,
            pause_version: data.pause_version,
            status: data.status || 'PAUSED',
            question: typeof data.question === 'string' ? data.question : '',
            partial_text: typeof data.partial_text === 'string' ? data.partial_text : '',
            can_continue: typeof data.can_continue === 'boolean' ? data.can_continue : true,
            can_stop: typeof data.can_stop === 'boolean' ? data.can_stop : true,
          };
        }
        if (type === 'stopped') {
          return {
            stopped: true,
            conversation_id: typeof data.conversation_id === 'string' ? data.conversation_id : null,
            title: typeof data.title === 'string' ? data.title : null,
            request_id: typeof data.request_id === 'string' ? data.request_id : '',
            partial_text: typeof data.partial_text === 'string' ? data.partial_text : '',
          };
        }
        if (type === 'approval_required') {
          const draft = data.draft;
          if (
            !draft || typeof draft !== 'object' ||
            typeof draft.draft_id !== 'string' ||
            typeof draft.order_id !== 'string' ||
            typeof draft.order_no !== 'string' ||
            typeof draft.question !== 'string'
          ) {
            throw new Error('售后确认草稿格式错误');
          }
          return {
            approval_required: true,
            conversation_id: typeof data.conversation_id === 'string' ? data.conversation_id : null,
            title: typeof data.title === 'string' ? data.title : null,
            draft: {
              draft_id: draft.draft_id,
              order_id: draft.order_id,
              order_no: draft.order_no,
              question: draft.question,
            },
          };
        }
        if (type === 'done') {
          if (!['answer', 'transfer'].includes(data.route) || typeof data.message !== 'string' ||
              !data.message.trim() || (data.order_id !== null && data.order_id !== undefined && typeof data.order_id !== 'string')) {
            throw new Error('回答结果格式错误');
          }
          return data as ChatAnswer;
        }
      }
      if (done) throw new Error('回答连接已中断，请重新发送');
    }
  } finally {
    try { await reader.cancel(); } finally { reader.releaseLock(); }
  }
}
