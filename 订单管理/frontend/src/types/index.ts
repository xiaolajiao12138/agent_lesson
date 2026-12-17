/** 前后端约定类型。Python 业务接口留给你实现，字段说明见 docs/接口练习约定.md。 */
export type Role = 'customer' | 'admin';
export interface User { id: string; username: string; name: string; role: Role; tenant_id: string }
export interface LoginInput { username: string; password: string }
export interface LoginResult { access_token: string; token_type: string; user: User }
export type OrderStatus = 'pending_payment' | 'paid' | 'shipped' | 'completed' | 'cancelled';
export interface OrderItem { sku: string; name: string; quantity: number; price_cents: number }
export interface Order { id: string; order_no: string; customer_id: string; customer_name: string; phone: string; address: string; items: OrderItem[]; total_cents: number; status: OrderStatus; created_at: string; tracking_no: string | null }
export interface OrderListRow { id: string; order: string; username: string; role: string; money: string; status: string }
export interface OrderListPage { item: OrderListRow[]; total: number; page: number; page_size: number }
export interface Page<T> { items: T[]; total: number; page: number; page_size: number }
// 订单查询使用 order；审批搜索继续使用 q，与各自后端接口保持一致。
export interface ListParams { order?: string; q?: string; status?: string; page?: number; page_size?: number }
export type ReviewStatus = 'pending_review' | 'approved' | 'rejected';
export interface TicketEvent { actor: string; action: string; note: string; created_at: string }
export interface Ticket { id: string; code: string; order_id: string | null; customer_id: string; customer_name: string; question: string; status: ReviewStatus; version: number; created_at: string; events: TicketEvent[] }
export interface TransferInput { question: string; order_id: string | null }
export interface TicketQuery { ticket_id?: string; status?: string }
export interface ReviewInput { ticket_id: string; tenant_id: string; reject_reason: string; version: number }
export interface ChatInput { message: string; history: { role: 'user' | 'assistant'; content: string }[]; conversation_id?: string | null }
export interface ChatAnswer { route: 'answer' | 'transfer'; message: string; order_id?: string | null; conversation_id?: string | null; title?: string | null }
export interface ConversationSummary { id: string; title: string; created_at: string; updated_at: string }
export interface SavedChatMessage { id: number; role: 'system' | 'user' | 'assistant' | 'tool'; message: string; content: { answer?: Pick<ChatAnswer, 'route' | 'order_id'>; error?: string; [key: string]: unknown }; status: 'pending' | 'complete' | 'failed' | 'interrupted'; created_at: string }
export interface ConversationDetail extends ConversationSummary { messages: SavedChatMessage[] }
export interface ChatViewMessage { id: string; role: 'user' | 'assistant'; content: string; route?: ChatAnswer['route']; ticket?: Ticket; order_id?: string | null; question?: string; error?: boolean; errorText?: string; streaming?: boolean; progress?: string }
export type KnowledgeCategory = 'after_sales' | 'refund' | 'shipping' | 'ticket' | 'order';
export type KnowledgeStatus = 'enabled' | 'draft';
export type KnowledgeIndexStatus = 'processing' | 'ready' | 'failed';
export interface KnowledgeDoc { id: string; title: string; file_name: string; file_size?: number; category: KnowledgeCategory; tags: string[]; content?: string; status: KnowledgeStatus; chunk_count: number; index_status?: KnowledgeIndexStatus; error_message?: string | null; updated_at: string; updated_by?: string }
export interface KnowledgeQuery { q?: string; category?: string; status?: string }
export interface KnowledgeRecallItem { doc_id: string; doc_title: string; chunk_index: number; snippet: string; score: number }
