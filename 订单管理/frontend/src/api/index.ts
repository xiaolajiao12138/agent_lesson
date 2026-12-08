/** 页面只通过 Axios 请求真实后端。业务接口由你在 Python 中实现。
 * 成功响应约定：{ code: 200, message: string, data: T }。
 */
import { http } from "../utils/http/axios";
import type { Result } from "../utils/http/axios/types";
import { consumeAnswerStream, type AnswerStreamEvent } from "../utils/answerStream";
import type {
  ChatAnswer,
  ChatInput,
  ConversationDetail,
  ConversationSummary,
  ListParams,
  LoginInput,
  LoginResult,
  Order,
  Page,
  OrderListPage,
  ReviewInput,
  Ticket,
  TicketQuery,
  TransferInput,
  User,
} from "../types";
const idPath = (id: string) => encodeURIComponent(id);

export const api = {
  login: (data: LoginInput): Promise<LoginResult> =>
    http.post<LoginResult>({ url: "/auth/login", data }, { withToken: false }),
  me: (): Promise<User> => http.get<User>({ url: "/auth/me" }),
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
  order: (id: string): Promise<Order> =>
    http.get<Order>({ url: `/orders/${idPath(id)}` }),
  answer: (data: ChatInput): Promise<ChatAnswer> =>
    http.post<ChatAnswer>({ url: "/agent/answer", data, timeout: 90000 }),
  answerStream: async (data: ChatInput, onEvent: (event: AnswerStreamEvent) => void, signal?: AbortSignal): Promise<ChatAnswer> => {
    const stream = await http.post<ReadableStream<Uint8Array>>(
      { url: '/agent/answer/stream', data, adapter: 'fetch', responseType: 'stream', timeout: 90000, signal },
      { isTransformResponse: false },
    );
    return consumeAnswerStream(stream, onEvent, signal);
  },
  transfer: (data: TransferInput, key: string): Promise<Ticket> =>
    http.post<Ticket>({
      url: "/tickets",
      data,
      headers: { "Idempotency-Key": key },
    }),
  tickets: (params: TicketQuery = {}) => http.get<Ticket[]>({ url: "/tickets", params }),
  ticket: (id: string): Promise<Ticket | null> =>
    http.get<Ticket | null>({ url: `/tickets/${idPath(id)}` }),
  approvals: (params: ListParams = {}): Promise<Page<Ticket>> =>
    http.get<Page<Ticket>>({ url: "/approvals", params }),
  review: (data: ReviewInput): Promise<Ticket> =>
    http.post<Ticket>({ url: "/tickets/review", data }),
};
