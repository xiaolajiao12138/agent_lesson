import { defineStore } from 'pinia';
import { api } from '../api';
import type {
  ChatViewMessage,
  ConversationDetail,
  ConversationSummary,
  DraftStatus,
  PendingTicketDraft,
  User,
} from '../types';

const pointerKey = (owner: string) => `order-management:current-conversation:${owner}`;
function savePointer(owner: string, id: string | null) {
  if (!owner) return;
  try {
    if (id) sessionStorage.setItem(pointerKey(owner), id);
    else sessionStorage.removeItem(pointerKey(owner));
  } catch { /* 禁止存储时仍可使用内存中的 Pinia。 */ }
}
function loadPointer(owner: string) {
  try { return sessionStorage.getItem(pointerKey(owner)); } catch { return null; }
}
function visibleMessages(detail: ConversationDetail): ChatViewMessage[] {
  let question = '';
  return detail.messages.flatMap((row): ChatViewMessage[] => {
    if (row.role !== 'user' && row.role !== 'assistant') return [];
    if (row.role === 'assistant' &&
        (Array.isArray(row.content.tool_calls) || (!row.message && row.status === 'complete'))) return [];
    if (row.role === 'user') question = row.message;
    return [{
      id: String(row.id), role: row.role, content: row.message,
      question: row.role === 'assistant' ? question : undefined,
      route: row.content.answer?.route, order_id: row.content.answer?.order_id,
      ticket: row.role === 'assistant' && row.content.ticket ? row.content.ticket : undefined,
      error: row.role === 'assistant' && row.status !== 'complete',
      errorText: row.status !== 'complete' ? (row.content.error || '上次回答未完成，请重新发送') : undefined,
    }];
  });
}

export const useChatStore = defineStore('chat', {
  state: () => ({
    owner: '', initialized: false, generation: 0,
    conversationId: null as string | null,
    title: '新对话', messages: [] as ChatViewMessage[], input: '', busy: false, restoring: false,
    conversations: [] as ConversationSummary[],
    pendingDraft: null as PendingTicketDraft | null,
    draftStatus: null as DraftStatus | null,
    canCancel: false,
    draftQuestion: '',
  }),
  actions: {
    clear() {
      savePointer(this.owner, null);
      const generation = this.generation + 1;
      this.$reset();
      this.generation = generation;
    },
    setPendingDraft(
      draft: PendingTicketDraft | null,
      status: DraftStatus | null = draft ? 'PENDING' : null,
      canCancel = false,
    ) {
      this.pendingDraft = draft;
      this.draftStatus = status;
      this.canCancel = canCancel;
      this.draftQuestion = draft?.question ?? '';
    },
    async initialize(user: User | null) {
      const owner = user ? JSON.stringify([user.tenant_id, user.id]) : '';
      if (this.owner === owner && this.initialized) return;
      if (this.owner !== owner) this.clear();
      this.owner = owner;
      if (!owner) return;
      const generation = ++this.generation;
      this.restoring = true;
      try {
        const conversations = await api.conversations();
        if (generation !== this.generation) return;
        this.conversations = conversations;
        const pointer = loadPointer(owner);
        if (pointer && conversations.some(item => item.id === pointer)) {
          const detail = await api.conversation(pointer);
          if (generation !== this.generation) return;
          this.restore(detail);
        } else savePointer(owner, null);
        this.initialized = true;
      } finally {
        if (generation === this.generation) this.restoring = false;
      }
    },
    restore(detail: ConversationDetail) {
      this.conversationId = detail.id;
      this.title = detail.title;
      this.messages = visibleMessages(detail);
      this.input = '';
      this.busy = false;
      const draft = detail.pending_draft ?? null;
      this.pendingDraft = draft;
      this.draftStatus = detail.draft_status ?? (draft ? 'PENDING' : null);
      this.canCancel = Boolean(detail.can_cancel);
      this.draftQuestion = draft?.question ?? '';
      savePointer(this.owner, detail.id);
    },
    async reloadCurrentConversation() {
      const id = this.conversationId;
      if (!id) return;
      const generation = this.generation;
      try {
        const detail = await api.conversation(id);
        if (generation === this.generation && this.conversationId === id) {
          this.restore(detail);
        }
      } catch { /* 刷新详情失败时保留当前提示 */ }
    },
    rememberConversation(id: string, title: string) {
      this.conversationId = id;
      this.title = title;
      savePointer(this.owner, id);
      const now = new Date().toISOString();
      const existing = this.conversations.find(item => item.id === id);
      this.conversations = [
        { id, title, created_at: existing?.created_at || now, updated_at: now },
        ...this.conversations.filter(item => item.id !== id),
      ];
    },
    async selectConversation(id: string) {
      if (this.busy || this.restoring || this.conversationId === id) return;
      const generation = ++this.generation;
      this.restoring = true;
      try {
        const detail = await api.conversation(id);
        if (generation === this.generation) this.restore(detail);
      } finally {
        if (generation === this.generation) this.restoring = false;
      }
    },
    newConversation() {
      ++this.generation;
      this.conversationId = null;
      this.title = '新对话';
      this.messages = [];
      this.input = '';
      this.busy = false;
      this.restoring = false;
      this.pendingDraft = null;
      this.draftStatus = null;
      this.canCancel = false;
      this.draftQuestion = '';
      savePointer(this.owner, null);
    },
  },
});
