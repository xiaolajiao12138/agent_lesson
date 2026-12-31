/** 前后端共享业务类型定义：
 * 核心接口契约直接从后端自动生成的 `openapi.d.ts`（Single Source of Truth）派生；
 * 后端修改 Pydantic Schema 后，执行 `backend/scripts/export_openapi.py` + `npm run gen:api`，
 * TypeScript 编译器会自动检查全前端是否存在字段漂移或不兼容变更。
 */
import type { components } from './openapi';

type ApiSchemas = components['schemas'];

// ---- 认证与用户（派生自后端 UserView / LoginInput / LoginResult） ----
export type User = ApiSchemas['UserView'];
export type Role = User['role'];
export type LoginInput = ApiSchemas['LoginInput'];
export type LoginResult = ApiSchemas['LoginResult'];

// ---- 订单（保留前端列表展示行与兼容结构） ----
export type OrderStatus = 'pending_payment' | 'paid' | 'shipped' | 'completed' | 'cancelled';
export interface OrderItem { sku: string; name: string; quantity: number; price_cents: number }
export interface Order { id: string; order_no: string; customer_id: string; customer_name: string; phone: string; address: string; items: OrderItem[]; total_cents: number; status: OrderStatus; created_at: string; tracking_no: string | null }
export interface OrderListRow { id: string; order: string; username: string; role: string; money: string; status: string }
export interface OrderListPage extends Omit<ApiSchemas['OrderResult'], 'item'> { item: OrderListRow[] }
export interface Page<T> { items: T[]; total: number; page: number; page_size: number }
// 订单查询使用 order；审批搜索继续使用 q，与各自后端接口保持一致。
export interface ListParams { order?: string; q?: string; status?: string; page?: number; page_size?: number }

// ---- 人工工单（派生自后端 agentticketsResult / TicketEventResult / agentticketsInput / approveInput） ----
export type Ticket = ApiSchemas['agentticketsResult'];
export type ReviewStatus = Ticket['status'];
export type TicketEvent = ApiSchemas['TicketEventResult'];
export type TransferInput = ApiSchemas['agentticketsInput'];
export interface TicketQuery { ticket_id?: string; status?: string }
export type ReviewInput = ApiSchemas['approveInput'];

// ---- 智能客服会话（派生自后端 AgentInput / ConversationSummary / SavedChatMessage / PendingTicketDraft） ----
export type ChatInput = ApiSchemas['AgentInput'];
export type AgentResumeInput = ApiSchemas['AgentResumeInput'];
export type PendingTicketDraft = ApiSchemas['PendingTicketDraft'];
export type DraftStatus = NonNullable<ApiSchemas['ConversationDetail']['draft_status']>;
export interface ChatAnswer {
  approval_required?: false;
  route: 'answer' | 'transfer';
  message: string;
  order_id?: string | null;
  conversation_id?: string | null;
  title?: string | null;
  ticket?: Ticket | null;
}
export interface ChatApprovalOutcome {
  approval_required: true;
  conversation_id?: string | null;
  title?: string | null;
  draft: PendingTicketDraft;
}
export type ChatStreamOutcome = ChatAnswer | ChatApprovalOutcome;
export type ConversationSummary = ApiSchemas['ConversationSummary'];
export type SavedChatMessage = Omit<ApiSchemas['SavedChatMessage'], 'content'> & {
  content: {
    answer?: Pick<ChatAnswer, 'route' | 'order_id'>;
    ticket?: Ticket;
    error?: string;
    [key: string]: unknown;
  };
};
export type ConversationDetail = Omit<ApiSchemas['ConversationDetail'], 'messages'> & {
  messages: SavedChatMessage[];
};
export interface ChatViewMessage { id: string; role: 'user' | 'assistant'; content: string; route?: ChatAnswer['route']; ticket?: Ticket; order_id?: string | null; question?: string; error?: boolean; errorText?: string; streaming?: boolean; progress?: string }

// ---- RAG 知识库（派生自后端 KnowledgeDocResult / KnowledgeRecallItem） ----
export type KnowledgeDoc = ApiSchemas['KnowledgeDocResult'];
export type KnowledgeCategory = KnowledgeDoc['category'];
export type KnowledgeStatus = KnowledgeDoc['status'];
export type KnowledgeIndexStatus = KnowledgeDoc['index_status'];
export interface KnowledgeQuery { q?: string; category?: string; status?: string }
export type KnowledgeRecallItem = ApiSchemas['KnowledgeRecallItem'];
