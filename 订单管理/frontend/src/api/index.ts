/** 页面只通过 Axios 请求真实后端。业务接口由你在 Python 中实现。
 * 成功响应约定：{ code: 200, message: string, data: T }。
 */
import { http } from "../utils/http/axios";
import type { Result } from "../utils/http/axios/types";
import { consumeAnswerStream, type AnswerStreamEvent } from "../utils/answerStream";
import type {
  AgentContinueInput,
  AgentControlResult,
  AgentPauseControlInput,
  AgentResumeInput,
  ChatInput,
  ChatStreamOutcome,
  ConversationDetail,
  ConversationSummary,
  KnowledgeDoc,
  KnowledgeQuery,
  KnowledgeRecallItem,
  KnowledgeStatus,
  ListParams,
  LoginInput,
  LoginResult,
  MemoryClearResult,
  MemoryCreateInput,
  MemoryOverviewResult,
  MemorySettingInput,
  MemorySettingResult,
  MemoryUpdateInput,
  OrderListPage,
  ReviewInput,
  Ticket,
  TicketQuery,
  TransferInput,
  User,
  UserMemoryItem,
} from "../types";
const idPath = (id: string) => encodeURIComponent(id);

export const api = {
  login: (data: LoginInput): Promise<LoginResult> =>
    http.post<LoginResult>({ url: "/auth/login", data }, { withToken: false }),
  refresh: (refresh_token: string): Promise<LoginResult> =>
    http.post<LoginResult>({ url: "/auth/refresh", data: { refresh_token } }, { withToken: false }),
  me: (): Promise<User> => http.get<User>({ url: "/auth/me" }),
  logout: (): Promise<null> => http.post<null>({ url: "/auth/logout" }),
  conversations: (): Promise<ConversationSummary[]> => http.get({ url: '/agent/conversations' }),
  conversation: (id: string): Promise<ConversationDetail> => http.get({ url: `/agent/conversations/${idPath(id)}` }),
  createOrder: (data: { order: string; money: string }) =>
    http.post<Result<null>>({ url: "/order/create", data }, { returnEnvelope: true }),
  updateOrder: (data: { id: string; money: string; status: string }) =>
    http.post<Result<null>>({ url: "/order/update", data }, { returnEnvelope: true }),
  orders: (params: ListParams = {}): Promise<OrderListPage> =>
    http.post<OrderListPage>({
      url: "/order/list",
      data: params,
    }),
  answerStream: async (data: ChatInput, onEvent: (event: AnswerStreamEvent) => void, signal?: AbortSignal): Promise<ChatStreamOutcome> => {
    const stream = await http.post<ReadableStream<Uint8Array>>(
      { url: '/agent/answer/stream', data, adapter: 'fetch', responseType: 'stream', timeout: 90000, signal },
      { isTransformResponse: false },
    );
    return consumeAnswerStream(stream, onEvent, signal);
  },
  resumeStream: async (data: AgentResumeInput, onEvent: (event: AnswerStreamEvent) => void, signal?: AbortSignal): Promise<ChatStreamOutcome> => {
    const stream = await http.post<ReadableStream<Uint8Array>>(
      { url: '/agent/answer/resume', data, adapter: 'fetch', responseType: 'stream', timeout: 90000, signal },
      { isTransformResponse: false },
    );
    return consumeAnswerStream(stream, onEvent, signal);
  },
  pauseAnswer: (data: AgentPauseControlInput): Promise<AgentControlResult> =>
    http.post<AgentControlResult>({ url: '/agent/answer/pause', data }),
  continueStream: async (data: AgentContinueInput, onEvent: (event: AnswerStreamEvent) => void, signal?: AbortSignal): Promise<ChatStreamOutcome> => {
    const stream = await http.post<ReadableStream<Uint8Array>>(
      { url: '/agent/answer/continue', data, adapter: 'fetch', responseType: 'stream', timeout: 90000, signal },
      { isTransformResponse: false },
    );
    return consumeAnswerStream(stream, onEvent, signal);
  },
  stopAnswer: (data: AgentPauseControlInput): Promise<AgentControlResult> =>
    http.post<AgentControlResult>({ url: '/agent/answer/stop', data }),
  transfer: (data: TransferInput, key: string): Promise<Ticket> =>
    http.post<Ticket>({
      url: "/tickets",
      data,
      headers: { "Idempotency-Key": key },
    }),
  tickets: (params: TicketQuery = {}) => http.get<Ticket[]>({ url: "/tickets", params }),
  ticket: (id: string): Promise<Ticket | null> =>
    http.get<Ticket | null>({ url: `/tickets/${idPath(id)}` }),
  review: (data: ReviewInput): Promise<Ticket> =>
    http.post<Ticket>({ url: "/tickets/review", data }),
  knowledgeList: (params: KnowledgeQuery = {}): Promise<KnowledgeDoc[]> =>
    http.get<KnowledgeDoc[]>({ url: "/knowledge", params }),
  knowledgeDetail: (id: string): Promise<KnowledgeDoc> =>
    http.get<KnowledgeDoc>({ url: `/knowledge/${idPath(id)}` }),
  uploadKnowledge: (formData: FormData): Promise<KnowledgeDoc> =>
    http.post<KnowledgeDoc>({
      url: "/knowledge/upload",
      data: formData,
      timeout: 90000,
    }),
  updateKnowledgeStatus: (id: string, status: KnowledgeStatus): Promise<KnowledgeDoc> =>
    http.patch<KnowledgeDoc>({
      url: `/knowledge/${idPath(id)}/status`,
      data: { status },
    }),
  deleteKnowledge: (id: string): Promise<null> =>
    http.delete<null>({ url: `/knowledge/${idPath(id)}` }),
  recallKnowledge: (query: string, top_k = 5): Promise<KnowledgeRecallItem[]> =>
    http.post<KnowledgeRecallItem[]>({
      url: "/knowledge/recall",
      data: { query, top_k },
    }),
  memories: (): Promise<MemoryOverviewResult> =>
    http.get<MemoryOverviewResult>({ url: "/memories" }),
  updateMemorySetting: (data: MemorySettingInput): Promise<MemorySettingResult> =>
    http.request<MemorySettingResult>({ url: "/memories/settings", method: "PUT", data }),
  createMemory: (data: MemoryCreateInput): Promise<UserMemoryItem> =>
    http.post<UserMemoryItem>({ url: "/memories", data }),
  updateMemory: (id: string, data: MemoryUpdateInput): Promise<UserMemoryItem> =>
    http.request<UserMemoryItem>({ url: `/memories/${idPath(id)}`, method: "PUT", data }),
  deleteMemory: (id: string): Promise<null> =>
    http.delete<null>({ url: `/memories/${idPath(id)}` }),
  clearMemories: (confirm = true): Promise<MemoryClearResult> =>
    http.delete<MemoryClearResult>({
      url: "/memories",
      params: { confirm },
    }),
};
