<script setup lang="ts">
import { computed, nextTick, onActivated, onBeforeUnmount, onDeactivated, onMounted, ref } from "vue";
import { storeToRefs } from "pinia";
import { NButton, NCard, NForm, NFormItem, NInput, NSelect } from "naive-ui";
import { api } from "../api";
import { auth } from "../stores/auth";
import { useChatStore } from "../stores/chat";
import { notify, showError } from "../stores/notice";
import type { ChatViewMessage as Message, OrderListRow } from "../types";
import Icon from "../components/Icon.vue";
import MemoryDrawer from "../components/MemoryDrawer.vue";
import Modal from "../components/Modal.vue";
import StatusBadge from "../components/StatusBadge.vue";
import { dateTime } from "../utils/format";
import { renderMarkdown } from "../utils/markdown";
const chat = useChatStore();
const { messages, input, busy, restoring, conversationId, title, conversations } = storeToRefs(chat);
const scroller = ref<HTMLElement | null>(null);
const composerInput = ref<{ focus?: () => void } | null>(null);
const orders = ref<OrderListRow[]>([]),
  showTransfer = ref(false),
  showMemory = ref(false),
  memorySyncTick = ref(0),
  activeRunRequestId = ref(""),
  pausingRequest = ref(false),
  stoppingRequest = ref(false),
  transferring = ref(false),
  refreshing = ref("");
const transferQuestion = ref(""),
  transferOrder = ref(""),
  transferKey = ref(""),
  activeMessage = ref<Message | null>(null);
const chatOwnerId = auth.user?.id;
const chatOwnerTenantId = auth.user?.tenant_id;
let conversationGeneration = 0,
  mounted = true;
let pageVisible = true,
  cachedScrollTop = 0,
  cachedScrollHeight = 0;
let answerController: AbortController | null = null;
let draftPollTimer: ReturnType<typeof setTimeout> | null = null;
const pendingDraft = computed(() => chat.pendingDraft ?? null);
const draftStatus = computed(() => chat.draftStatus ?? null);
const canCancelDraft = computed(() => Boolean(chat.canCancel));
const pausedTurn = computed(() => chat.pausedTurn ?? null);
const hasPausedLock = computed(() => pausedTurn.value !== null);
const draftQuestion = computed({
  get: () => chat.draftQuestion ?? "",
  set: (val: string) => { chat.draftQuestion = val; },
});
function stopDraftPolling() {
  if (draftPollTimer !== null) {
    clearTimeout(draftPollTimer);
    draftPollTimer = null;
  }
}
async function focusComposer() {
  await nextTick();
  setTimeout(() => {
    if (
      !mounted ||
      !pageVisible ||
      busy.value ||
      restoring.value ||
      draftStatus.value !== null ||
      hasPausedLock.value ||
      showTransfer.value ||
      showMemory.value
    ) {
      return;
    }
    composerInput.value?.focus?.();
    const raw = scroller.value?.parentElement?.querySelector<HTMLTextAreaElement>(
      'textarea[aria-label="输入你的问题"]',
    );
    if (raw && !raw.disabled) raw.focus();
  }, 0);
}
function scheduleDraftPolling() {
  stopDraftPolling();
  if (
    !mounted ||
    !pageVisible ||
    (draftStatus.value !== "CONFIRMING" && draftStatus.value !== "CANCELLING")
  ) {
    return;
  }
  const expectedId = conversationId.value;
  const generation = conversationGeneration;
  draftPollTimer = setTimeout(async () => {
    if (!isActive(generation) || !pageVisible || conversationId.value !== expectedId) return;
    await chat.reloadCurrentConversation?.();
    scheduleDraftPolling();
  }, 2500);
}
const isActive = (generation: number) =>
  mounted &&
  generation === conversationGeneration &&
  auth.user?.id === chatOwnerId &&
  auth.user?.tenant_id === chatOwnerTenantId;
// KeepAlive 切页只停用组件，保留消息并继续接收流；真正卸载时才取消请求。
onDeactivated(() => {
  pageVisible = false;
  stopDraftPolling();
  if (scroller.value) {
    cachedScrollTop = scroller.value.scrollTop;
    cachedScrollHeight = scroller.value.scrollHeight;
  }
  showTransfer.value = false;
  showMemory.value = false;
});
onActivated(async () => {
  pageVisible = true;
  scheduleDraftPolling();
  await nextTick();
  // 等待 NCard 等子组件完成过渡/布局后再滚动，避免位置不准
  setTimeout(() => {
    if (!pageVisible || !scroller.value) return;
    const el = scroller.value;
    const newHeight = el.scrollHeight;
    const client = el.clientHeight;
    const wasNearBottom =
      cachedScrollHeight - cachedScrollTop - client < 40;
    if (wasNearBottom) {
      // 切页前在底部附近（用户看的是最新消息），回来也滚到底
      el.scrollTop = newHeight;
    } else if (newHeight > cachedScrollHeight) {
      // 切页期间有新内容追加到了底部，保持相对位置
      el.scrollTop = cachedScrollTop + (newHeight - cachedScrollHeight);
    } else {
      // 无新内容，恢复原位置
      el.scrollTop = cachedScrollTop;
    }
  }, 0);
});
onBeforeUnmount(() => {
  mounted = false;
  stopDraftPolling();
  ++conversationGeneration;
  answerController?.abort();
});
const suggestions = [
  "我的订单发货了吗？",
  "我想申请退换货",
  "需要人工客服协助",
];
async function scrollBottom() {
  await nextTick();
  if (!pageVisible || !mounted || !scroller.value) return;
  // 延迟一帧确保 NCard 等子组件完成布局，再滚到最新位置
  setTimeout(() => {
    if (!pageVisible || !mounted || !scroller.value) return;
    const el = scroller.value;
    el.scrollTop = el.scrollHeight;
    // 同步缓存，避免下次 onDeactivated 读到过期值
    cachedScrollTop = el.scrollTop;
    cachedScrollHeight = el.scrollHeight;
  }, 0);
}
onMounted(async () => {
  if (!auth.user) return;
  const generation = conversationGeneration;
  try {
    await chat.initialize(auth.user);
  } catch (error) {
    showError(error);
  }
  if (!isActive(generation)) return;
  scheduleDraftPolling();
  try {
    orders.value = (await api.orders({ page_size: 100 })).item;
  } catch (error) {
    showError(error);
  }
  if (!isActive(generation)) return;
  scrollBottom();
});
async function send(value?: string) {
  const question = (value || input.value).trim();
  if (
    !question ||
    busy.value ||
    restoring.value ||
    draftStatus.value !== null ||
    hasPausedLock.value
  ) {
    return;
  }
  const generation = conversationGeneration;
  const history = messages.value
    .filter((item) => !item.error && !item.streaming && !item.paused && !item.stopped)
    .slice(-10)
    .map((item) => ({ role: item.role, content: item.content }));
  messages.value.push({
    id: crypto.randomUUID(),
    role: "user",
    content: question,
  });
  input.value = "";
  busy.value = true;
  pausingRequest.value = false;
  stoppingRequest.value = false;
  activeRunRequestId.value = "";
  scrollBottom();
  const controller = new AbortController();
  answerController = controller;
  const answerId = crypto.randomUUID();
  messages.value.push({
    id: answerId,
    role: "assistant",
    content: "",
    question,
    streaming: true,
    progress: "正在连接客服",
  });
  const answerCard = messages.value[messages.value.length - 1]!;
  try {
    const answer = await api.answerStream(
      { message: question, history, conversation_id: conversationId.value },
      (event) => {
        if (!isActive(generation)) return;
        if (event.type === "conversation") {
          chat.rememberConversation(event.id, event.title);
          if (event.request_id) {
            activeRunRequestId.value = event.request_id;
            answerCard.request_id = event.request_id;
          }
        } else if (event.type === "reset_delta") {
          answerCard.content = "";
          answerCard.progress = event.message;
        } else if (event.type === "delta") {
          answerCard.content += event.content;
        } else {
          answerCard.progress = event.message;
        }
        scrollBottom();
      },
      controller.signal,
    );
    if (!isActive(generation)) return;
    if (answer.conversation_id && answer.title) {
      chat.rememberConversation(answer.conversation_id, answer.title);
    }
    if (answer.approval_required) {
      messages.value = messages.value.filter((item) => item.id !== answerId);
      chat.setPausedTurn?.(null);
      chat.setPendingDraft?.(answer.draft, "PENDING", false);
      scrollBottom();
      return;
    }
    if (answer.paused) {
      Object.assign(answerCard, {
        content: answer.partial_text,
        request_id: answer.request_id,
        streaming: false,
        pausing: false,
        paused: true,
        pauseRecoveryRequired: !answer.can_continue,
        error: false,
      });
      chat.setPausedTurn?.({
        request_id: answer.request_id,
        pause_version: answer.pause_version,
        status: answer.status,
        question: answer.question || question,
        partial_text: answer.partial_text,
        can_continue: answer.can_continue,
        can_stop: answer.can_stop,
      });
      scrollBottom();
      return;
    }
    if (answer.stopped) {
      Object.assign(answerCard, {
        content: answer.partial_text,
        streaming: false,
        pausing: false,
        paused: false,
        stopped: true,
        error: false,
      });
      chat.setPausedTurn?.(null);
      scrollBottom();
      return;
    }
    chat.setPausedTurn?.(null);
    Object.assign(answerCard, {
      content: answer.message,
      route: answer.route,
      order_id: answer.order_id,
      ticket: answer.ticket || undefined,
      streaming: false,
      pausing: false,
      paused: false,
    });
    // 对话中 Agent 可能通过自然语言工具保存、更新或删除了长期记忆，通知抽屉按需同步最新状态
    ++memorySyncTick.value;
  } catch (error) {
    if (!isActive(generation)) return;
    if ((pausingRequest.value || stoppingRequest.value) && conversationId.value) {
      // 客户端在暂停/停止途中若因网络波动未收到 SSE 终态回执，主动向服务端重新核对真实持久化状态
      await chat.reloadCurrentConversation?.();
      return;
    }
    Object.assign(answerCard, {
      streaming: false,
      pausing: false,
      error: true,
      errorText: error instanceof Error ? error.message : "请求失败，请重试",
    });
    if (conversationId.value) void chat.reloadCurrentConversation?.();
  } finally {
    if (answerController === controller) answerController = null;
    if (isActive(generation)) {
      busy.value = false;
      pausingRequest.value = false;
      stoppingRequest.value = false;
      activeRunRequestId.value = "";
      scrollBottom();
      void focusComposer();
    } else if (mounted && generation === conversationGeneration) {
      messages.value = messages.value.filter((item) => item.id !== answerId);
    }
  }
}

async function requestPause(targetCard?: Message) {
  const cid = conversationId.value;
  const reqId = targetCard?.request_id || activeRunRequestId.value;
  if (!cid || !reqId || !busy.value || pausingRequest.value || stoppingRequest.value) return;
  pausingRequest.value = true;
  const card =
    targetCard || [...messages.value].reverse().find((m) => m.role === "assistant" && m.streaming);
  if (card) {
    card.pausing = true;
    card.progress = "正在等待安全暂停点…";
  }
  try {
    // 独立控制通道：先向后端发送暂停请求，严禁直接 abort 原 SSE 连接代替暂停
    const res = await api.pauseAnswer({ conversation_id: cid, request_id: reqId });
    if (res.status === "paused" && !busy.value) {
      await chat.reloadCurrentConversation?.();
    }
  } catch (error) {
    pausingRequest.value = false;
    if (card) card.pausing = false;
    showError(error);
    await chat.reloadCurrentConversation?.();
  }
}

async function continuePausedAnswer() {
  const pt = pausedTurn.value;
  const cid = conversationId.value;
  if (!pt || !cid || !pt.can_continue || busy.value || restoring.value) return;

  const generation = conversationGeneration;
  let answerCard = [...messages.value]
    .reverse()
    .find((m) => m.role === "assistant" && (m.paused || m.request_id === pt.request_id));
  if (!answerCard) {
    messages.value.push({
      id: `paused-${pt.request_id}`,
      role: "assistant",
      content: pt.partial_text || "",
      question: pt.question,
      request_id: pt.request_id,
    });
    answerCard = messages.value[messages.value.length - 1]!;
  }

  busy.value = true;
  pausingRequest.value = false;
  stoppingRequest.value = false;
  activeRunRequestId.value = pt.request_id;
  Object.assign(answerCard, {
    paused: false,
    pausing: false,
    pauseRecoveryRequired: false,
    streaming: true,
    progress: "正在继续回答…",
    error: false,
  });
  const controller = new AbortController();
  answerController = controller;

  try {
    const outcome = await api.continueStream(
      {
        conversation_id: cid,
        request_id: pt.request_id,
        pause_version: pt.pause_version,
      },
      (event) => {
        if (!isActive(generation) || conversationId.value !== cid) return;
        if (event.type === "conversation") {
          chat.rememberConversation(event.id, event.title);
          if (event.request_id) {
            activeRunRequestId.value = event.request_id;
            answerCard!.request_id = event.request_id;
          }
        } else if (event.type === "reset_delta") {
          // 整体替换未完成模型片段，严禁将前后两次生成半截拼接
          answerCard!.content = "";
          answerCard!.progress = event.message;
        } else if (event.type === "delta") {
          answerCard!.content += event.content;
        } else {
          answerCard!.progress = event.message;
        }
        scrollBottom();
      },
      controller.signal,
    );
    if (!isActive(generation) || conversationId.value !== cid) return;
    if (outcome.approval_required) {
      messages.value = messages.value.filter((item) => item.id !== answerCard!.id);
      chat.setPausedTurn?.(null);
      chat.setPendingDraft?.(outcome.draft, "PENDING", false);
      scrollBottom();
      return;
    }
    if (outcome.paused) {
      Object.assign(answerCard, {
        content: outcome.partial_text,
        request_id: outcome.request_id,
        streaming: false,
        pausing: false,
        paused: true,
        pauseRecoveryRequired: !outcome.can_continue,
        error: false,
      });
      chat.setPausedTurn?.({
        request_id: outcome.request_id,
        pause_version: outcome.pause_version,
        status: outcome.status,
        question: outcome.question || pt.question,
        partial_text: outcome.partial_text,
        can_continue: outcome.can_continue,
        can_stop: outcome.can_stop,
      });
      scrollBottom();
      return;
    }
    if (outcome.stopped) {
      Object.assign(answerCard, {
        content: outcome.partial_text,
        streaming: false,
        pausing: false,
        paused: false,
        stopped: true,
        error: false,
      });
      chat.setPausedTurn?.(null);
      scrollBottom();
      return;
    }
    chat.setPausedTurn?.(null);
    Object.assign(answerCard, {
      content: outcome.message,
      route: outcome.route,
      order_id: outcome.order_id,
      ticket: outcome.ticket || undefined,
      streaming: false,
      pausing: false,
      paused: false,
      stopped: false,
    });
    ++memorySyncTick.value;
  } catch (error) {
    if (!isActive(generation) || conversationId.value !== cid) return;
    showError(error);
    await chat.reloadCurrentConversation?.();
  } finally {
    if (answerController === controller) answerController = null;
    if (isActive(generation)) {
      busy.value = false;
      pausingRequest.value = false;
      stoppingRequest.value = false;
      activeRunRequestId.value = "";
      scrollBottom();
      void focusComposer();
    }
  }
}

async function stopCurrentOrPausedAnswer(targetCard?: Message) {
  const cid = conversationId.value;
  const reqId =
    targetCard?.request_id || pausedTurn.value?.request_id || activeRunRequestId.value;
  if (!cid || !reqId || stoppingRequest.value) return;
  stoppingRequest.value = true;
  try {
    const res = await api.stopAnswer({ conversation_id: cid, request_id: reqId });
    const card =
      targetCard ||
      [...messages.value]
        .reverse()
        .find((m) => m.role === "assistant" && (m.streaming || m.paused || m.request_id === reqId));
    if (card) {
      Object.assign(card, {
        content: card.content || res.partial_text || "",
        streaming: false,
        pausing: false,
        paused: false,
        pauseRecoveryRequired: false,
        stopped: true,
        error: false,
      });
    }
    chat.setPausedTurn?.(null);
  } catch (error) {
    showError(error);
    await chat.reloadCurrentConversation?.();
  } finally {
    stoppingRequest.value = false;
    pausingRequest.value = false;
    void focusComposer();
  }
}
async function refreshDraftStatus() {
  if (!conversationId.value || busy.value || restoring.value) return;
  await chat.reloadCurrentConversation?.();
  scheduleDraftPolling();
  scrollBottom();
}
async function submitDraftDecision(action: "confirm" | "cancel") {
  const draft = pendingDraft.value;
  const cid = conversationId.value;
  if (!draft || !cid || busy.value || restoring.value) return;
  const trimmedQuestion = draftQuestion.value.trim();
  if (action === "confirm" && !trimmedQuestion) return;

  const generation = conversationGeneration;
  busy.value = true;
  stopDraftPolling();
  const controller = new AbortController();
  answerController = controller;
  const answerId = crypto.randomUUID();
  messages.value.push({
    id: answerId,
    role: "assistant",
    content: "",
    streaming: true,
    progress: action === "confirm" ? "正在提交售后工单" : "正在取消售后申请",
  });
  const answerCard = messages.value[messages.value.length - 1]!;
  try {
    const outcome = await api.resumeStream(
      {
        conversation_id: cid,
        draft_id: draft.draft_id,
        action,
        question: action === "confirm" ? trimmedQuestion : null,
      },
      (event) => {
        if (!isActive(generation) || conversationId.value !== cid) return;
        if (event.type === "conversation") chat.rememberConversation(event.id, event.title);
        else if (event.type === "delta") answerCard.content += event.content;
        else answerCard.progress = event.message;
        scrollBottom();
      },
      controller.signal,
    );
    if (!isActive(generation) || conversationId.value !== cid) return;
    if (!outcome.approval_required && !outcome.paused && !outcome.stopped) {
      chat.setPendingDraft?.(null, null, false);
      Object.assign(answerCard, {
        content: outcome.message,
        route: outcome.route,
        order_id: outcome.order_id,
        ticket: outcome.ticket || undefined,
        streaming: false,
      });
      notify(action === "confirm" ? "售后申请已确认提交" : "已取消售后申请");
    }
  } catch (error) {
    if (!isActive(generation) || conversationId.value !== cid) return;
    messages.value = messages.value.filter((item) => item.id !== answerId);
    showError(error);
    await chat.reloadCurrentConversation?.();
    scheduleDraftPolling();
  } finally {
    if (answerController === controller) answerController = null;
    if (isActive(generation)) {
      busy.value = false;
      scrollBottom();
      void focusComposer();
    }
  }
}
function openTransfer(message?: Message) {
  activeMessage.value = message || null;
  transferQuestion.value =
    message?.question ||
    [...messages.value].reverse().find((item) => item.role === "user")
      ?.content ||
    "";
  transferOrder.value = message?.order_id || "";
  transferKey.value = crypto.randomUUID();
  showTransfer.value = true;
}
async function transfer() {
  if (transferring.value || !transferQuestion.value.trim()) return;
  transferring.value = true;
  const generation = conversationGeneration,
    sourceMessage = activeMessage.value;
  try {
    const ticket = await api.transfer(
      {
        question: transferQuestion.value.trim(),
        order_id: transferOrder.value || null,
      },
      transferKey.value,
    );
    if (!isActive(generation)) return;
    if (sourceMessage) sourceMessage.ticket = ticket;
    else
      messages.value.push({
        id: crypto.randomUUID(),
        role: "assistant",
        content: "已提交人工服务申请，你可以在下方查看处理进度。",
        ticket,
      });
    showTransfer.value = false;
    scrollBottom();
    notify("人工服务申请已提交");
  } catch (error) {
    if (isActive(generation)) showError(error);
  } finally {
    if (isActive(generation)) transferring.value = false;
  }
}
async function refreshTicket(message: Message) {
  if (!message.ticket) return;
  refreshing.value = message.ticket.id;
  try {
    const ticket = await api.ticket(message.ticket.id);
    if (!ticket) {
      notify("未查到可查看的工单");
      return;
    }
    message.ticket = ticket;
    notify("处理进度已更新");
  } catch (error) {
    showError(error);
  } finally {
    refreshing.value = "";
  }
}
function resetChat() {
  ++conversationGeneration;
  stopDraftPolling();
  answerController?.abort();
  answerController = null;
  chat.newConversation();
  showTransfer.value = false;
  transferring.value = false;
  cachedScrollTop = 0;
  cachedScrollHeight = 0;
  void focusComposer();
}

async function selectConversation(id: string) {
  ++conversationGeneration;
  stopDraftPolling();
  showTransfer.value = false;
  cachedScrollTop = 0;
  cachedScrollHeight = 0;
  try {
    await chat.selectConversation(id);
    scheduleDraftPolling();
    cachedScrollTop = 0;
    scrollBottom();
    void focusComposer();
  } catch (error) {
    showError(error);
  }
}
const conversationOptions = computed(() => conversations.value.map(item => ({
  label: item.title, value: item.id,
})));

const transferOrderOptions = computed(() => [
  { label: "不关联具体订单", value: "" },
  ...orders.value.map((order) => ({
    label: `${order.order}`,
    value: order.id,
  })),
]);
</script>

<template>
  <div class="page-heading">
    <div>
      <div class="eyebrow">CUSTOMER SERVICE</div>
      <h1>智能客服<span class="heading-tag">订单与售后</span></h1>
      <p>随时描述你的问题，复杂事项可转交人工处理。</p>
    </div>
    <div class="heading-actions">
      <NButton data-testid="open-memory-drawer-btn" @click="showMemory = true"
        ><template #icon><Icon name="spark" :size="17" /></template>我的记忆</NButton
      >
      <NButton @click="resetChat"
        ><template #icon><Icon name="plus" :size="17" /></template>新对话</NButton
      >
    </div>
  </div>
  <div class="chat-workspace">
    <section class="chat-panel">
      <div class="conversation-picker">
        <NSelect
          :value="conversationId"
          :options="conversationOptions"
          :disabled="busy || restoring"
          :loading="restoring"
          placeholder="选择已保存的对话"
          aria-label="选择历史对话"
          @update:value="selectConversation"
        />
      </div>
      <header class="chat-panel-header">
        <div class="assistant-avatar"><Icon name="spark" :size="22" /></div>
        <div>
          <strong>{{ title }}</strong><small>订单服务助手 · 对话自动保存</small>
        </div>
        <span class="subtle-chip">AI ASSISTANT</span>
      </header>
      <div ref="scroller" class="message-list" aria-live="polite">
        <div v-if="messages.length === 0" class="chat-welcome">
          <div class="welcome-symbol"><Icon name="spark" :size="31" /></div>
          <h2>你好，{{ auth.user?.name }}。</h2>
          <p>关于订单、物流或售后，有什么可以帮你？</p>
          <div class="naive-suggestions">
            <NButton
              v-for="suggestion in suggestions"
              :key="suggestion"
              @click="send(suggestion)"
              ><template #icon
                ><Icon
                  :name="
                    suggestion.includes('人工')
                      ? 'headset'
                      : suggestion.includes('退')
                        ? 'clipboard'
                        : 'truck'
                  "
                  :size="18" /></template
              >{{ suggestion }}</NButton
            >
          </div>
        </div>
        <div
          v-for="message in messages"
          :key="message.id"
          class="message"
          :class="message.role"
        >
          <div class="message-avatar">
            <Icon
              v-if="message.role === 'assistant'"
              name="spark"
              :size="17"
            /><span v-else>{{ auth.user?.name.slice(0, 1) }}</span>
          </div>
          <div class="message-body">
            <small class="message-name">{{
              message.role === "assistant" ? "订单服务助手" : "我"
            }}</small>
            <NCard
              v-if="message.role === 'assistant'"
              size="small"
              class="answer-card"
              :class="{ 'answer-card-error': message.error }"
              :aria-busy="message.streaming || false"
            >
              <template #header
                ><div class="answer-card-heading">
                  <span><Icon name="spark" :size="16" />订单答复</span
                  ><small>{{
                    message.pausing
                      ? "正在等待安全暂停点…"
                      : message.streaming
                        ? message.progress
                        : message.paused
                          ? message.pauseRecoveryRequired
                            ? "暂停快照缺失"
                            : "已暂停"
                          : message.stopped
                            ? "已停止"
                            : message.error
                              ? "回答未完成"
                              : "回答完成"
                  }}</small>
                </div></template
              >
              <div v-if="message.content" class="answer-content">
                <div
                  class="markdown-body"
                  v-html="renderMarkdown(message.content, Boolean(message.streaming))"
                />
                <span
                  v-if="message.streaming"
                  class="stream-cursor"
                  aria-hidden="true"
                  >▍</span
                >
              </div>
              <div v-else-if="message.streaming" class="answer-placeholder">
                {{ message.pausing ? "正在等待安全暂停点，请稍候…" : "正在整理回复，请稍候…" }}
              </div>
              <div v-else-if="message.paused" class="answer-placeholder">
                本轮回答已暂停，你可以随时点击下方“继续回答”或“停止回答”。
              </div>
              <div v-else-if="message.stopped" class="answer-placeholder">
                已停止本轮回答。
              </div>
              <p
                v-if="message.paused && message.pauseRecoveryRequired"
                class="stream-error"
                role="alert"
              >
                该暂停任务的恢复快照已缺失或失效，无法继续生成；请点击“停止回答”安全结束后重新提问。
              </p>
              <p v-if="message.stopped && message.content" class="stopped-tag">
                已停止回答（保留停止前已生成内容）
              </p>
              <p v-if="message.error" class="stream-error" role="alert">
                {{ message.errorText }}
              </p>
              <div
                v-if="
                  message.streaming &&
                  conversationId &&
                  (message.request_id || activeRunRequestId) &&
                  draftStatus === null
                "
                class="run-control-bar"
              >
                <NButton
                  size="tiny"
                  secondary
                  data-testid="pause-answer-btn"
                  :loading="pausingRequest || message.pausing"
                  :disabled="pausingRequest || Boolean(message.pausing) || stoppingRequest"
                  @click="requestPause(message)"
                >{{ pausingRequest || message.pausing ? "正在暂停…" : "暂停" }}</NButton>
                <NButton
                  size="tiny"
                  secondary
                  type="error"
                  data-testid="stop-answer-btn"
                  :loading="stoppingRequest"
                  :disabled="stoppingRequest"
                  @click="stopCurrentOrPausedAnswer(message)"
                >停止回答</NButton>
              </div>
              <div
                v-else-if="message.paused && pausedTurn && !busy && draftStatus === null"
                class="run-control-bar"
              >
                <NButton
                  v-if="pausedTurn.can_continue && !message.pauseRecoveryRequired"
                  size="tiny"
                  type="primary"
                  data-testid="continue-answer-btn"
                  :disabled="stoppingRequest"
                  @click="continuePausedAnswer"
                >继续回答</NButton>
                <NButton
                  size="tiny"
                  secondary
                  type="error"
                  data-testid="stop-answer-btn"
                  :loading="stoppingRequest"
                  :disabled="stoppingRequest"
                  @click="stopCurrentOrPausedAnswer(message)"
                >停止回答</NButton>
              </div>
            </NCard>
            <div v-else class="message-bubble">{{ message.content }}</div>
            <NButton
              v-if="
                message.route === 'transfer' &&
                !message.ticket &&
                !message.streaming &&
                !message.error
              "
              class="transfer-button"
              @click="openTransfer(message)"
              ><template #icon><Icon name="headset" :size="17" /></template
              >转人工客服</NButton
            >
            <NCard v-if="message.ticket" size="small" class="naive-chat-ticket">
              <div class="ticket-card-title">
                <span><Icon name="clipboard" :size="18" />人工服务申请</span
                ><StatusBadge :status="message.ticket.status" />
              </div>
              <strong>{{ message.ticket.code }}</strong>
              <p>{{ message.ticket.question }}</p>
              <div
                v-if="message.ticket.status !== 'pending_review'"
                class="review-note"
              >
                处理意见：{{
                  message.ticket.events.at(-1)?.note || "请等待客服进一步联系。"
                }}
              </div>
              <div class="ticket-card-bottom">
                <small>{{ dateTime(message.ticket.created_at) }}</small
                ><NButton
                  text
                  type="primary"
                  :loading="refreshing === message.ticket.id"
                  @click="refreshTicket(message)"
                  ><template #icon><Icon name="refresh" :size="14" /></template
                  >刷新进度</NButton
                >
              </div>
            </NCard>
          </div>
        </div>

        <div v-if="pendingDraft && draftStatus" class="message assistant">
          <div class="message-avatar"><Icon name="clipboard" :size="17" /></div>
          <div class="message-body">
            <small class="message-name">售后申请确认</small>
            <NCard size="small" class="answer-card draft-confirm-card">
              <template #header>
                <div class="answer-card-heading">
                  <span><Icon name="clipboard" :size="16" />待确认售后工单草稿</span>
                  <small>{{
                    draftStatus === "PENDING"
                      ? "请核对后确认或取消"
                      : draftStatus === "RECOVERY_REQUIRED"
                        ? "需状态核对"
                        : "正在处理中…"
                  }}</small>
                </div>
              </template>

              <div class="draft-order-lock">
                <span>关联订单：<strong>{{ pendingDraft.order_no }}</strong></span>
                <small class="lock-tag"><Icon name="shield" :size="13" />后端已锁定归属</small>
              </div>

              <div v-if="draftStatus === 'PENDING'" class="draft-editor">
                <label class="draft-label">售后问题描述（可微调）</label>
                <NInput
                  v-model:value="draftQuestion"
                  type="textarea"
                  :maxlength="2000"
                  show-count
                  :disabled="busy"
                  :autosize="{ minRows: 3, maxRows: 6 }"
                  placeholder="请核对或补充售后问题描述"
                  :input-props="{ 'aria-label': '售后问题描述草稿' }"
                />
                <div class="draft-actions">
                  <NButton
                    data-testid="cancel-draft-btn"
                    :disabled="busy"
                    @click="submitDraftDecision('cancel')"
                  >取消申请</NButton>
                  <NButton
                    type="primary"
                    data-testid="confirm-draft-btn"
                    :loading="busy"
                    :disabled="busy || !draftQuestion.trim()"
                    @click="submitDraftDecision('confirm')"
                  >确认提交</NButton>
                </div>
              </div>

              <div
                v-else-if="draftStatus === 'CONFIRMING' || draftStatus === 'CANCELLING'"
                class="draft-processing"
              >
                <p>{{ draftQuestion }}</p>
                <div class="draft-actions">
                  <small>正在处理该售后草稿，系统将自动同步最新状态…</small>
                  <NButton size="small" :disabled="busy" @click="refreshDraftStatus">
                    <template #icon><Icon name="refresh" :size="14" /></template>刷新状态
                  </NButton>
                </div>
              </div>

              <div v-else class="draft-recovery">
                <p class="stream-error" role="alert">
                  当前售后草稿断点需恢复核对，请先刷新会话状态；若无需提交可安全取消。
                </p>
                <div class="draft-actions">
                  <NButton size="small" :disabled="busy" @click="refreshDraftStatus">
                    <template #icon><Icon name="refresh" :size="14" /></template>刷新状态
                  </NButton>
                  <NButton
                    v-if="canCancelDraft"
                    size="small"
                    type="warning"
                    data-testid="safe-cancel-draft-btn"
                    :disabled="busy"
                    @click="submitDraftDecision('cancel')"
                  >安全取消申请</NButton>
                </div>
              </div>
            </NCard>
          </div>
        </div>
      </div>
      <NForm class="chat-composer" @submit.prevent="send()">
        <NInput
          ref="composerInput"
          v-model:value="input"
          type="textarea"
          :placeholder="
            draftStatus !== null
              ? '请先确认或取消上方的售后申请草稿…'
              : hasPausedLock
                ? '当前回答已暂停，请先点击上方“继续回答”或“停止回答”…'
                : '输入订单问题，Enter 发送，Shift + Enter 换行…'
          "
          :maxlength="2000"
          :autosize="{ minRows: 2, maxRows: 5 }"
          :disabled="busy || restoring || draftStatus !== null || hasPausedLock"
          :input-props="{ 'aria-label': '输入你的问题' }"
          @keydown.enter.exact.prevent="send()"
        />
        <div class="composer-footer">
          <small
            ><Icon
              name="shield"
              :size="13"
            />请勿发送密码、验证码等敏感信息</small
          ><NButton
            type="primary"
            :loading="busy"
            :disabled="busy || restoring || draftStatus !== null || hasPausedLock || !input.trim()"
            attr-type="submit"
            ><template #icon><Icon name="send" :size="16" /></template
            >发送</NButton
          >
        </div>
      </NForm>
    </section>
    <aside class="service-aside">
      <NCard title="服务就在身边" class="naive-guide-card">
        <div class="guide-item">
          <span><Icon name="box" :size="19" /></span>
          <div>
            <strong>订单咨询</strong>
            <p>了解订单状态、商品与物流信息。</p>
          </div>
        </div>
        <div class="guide-item">
          <span><Icon name="clipboard" :size="19" /></span>
          <div>
            <strong>售后申请</strong>
            <p>描述问题并关联订单，方便客服核实。</p>
          </div>
        </div>
        <div class="guide-item">
          <span><Icon name="headset" :size="19" /></span>
          <div>
            <strong>人工跟进</strong>
            <p>复杂问题提交人工，随时刷新处理进度。</p>
          </div>
        </div>
      </NCard>
      <NCard title="需要进一步帮助？" class="naive-guide-card"
        ><p>直接提交你的问题，交由人工客服继续处理。</p>
        <NButton class="contact-human" @click="openTransfer()"
          >联系人工客服</NButton
        ></NCard
      >
    </aside>
  </div>
  <Modal
    v-if="showTransfer"
    title="提交人工服务申请"
    :busy="transferring"
    @close="showTransfer = false"
  >
    <NForm :disabled="transferring" @submit.prevent="transfer">
      <p class="form-hint transfer-hint">
        请描述需要处理的问题，关联订单可以帮助管理员更快核实。
      </p>
      <NFormItem label="关联订单（可选）"
        ><NSelect
          v-model:value="transferOrder"
          :options="transferOrderOptions"
          filterable
          aria-label="关联订单"
      /></NFormItem>
      <NFormItem label="问题描述" required>
        <NInput
          v-model:value="transferQuestion"
          type="textarea"
          :maxlength="2000"
          show-count
          :autosize="{ minRows: 5, maxRows: 8 }"
          placeholder="请详细描述需要客服处理的问题"
          :input-props="{ 'aria-label': '问题描述' }"
        />
      </NFormItem>
      <div class="modal-actions">
        <NButton :disabled="transferring" @click="showTransfer = false"
          >取消</NButton
        ><NButton
          type="primary"
          attr-type="submit"
          :loading="transferring"
          :disabled="transferring || !transferQuestion.trim()"
          >提交申请</NButton
        >
      </div>
    </NForm>
  </Modal>
  <MemoryDrawer
    v-if="showMemory"
    :sync-tick="memorySyncTick"
    @close="showMemory = false"
  />
</template>

<style scoped>
.heading-actions {
  display: flex;
  align-items: center;
  gap: 10px;
}
.conversation-picker { padding: 12px 20px 0; }
.answer-card {
  min-width: min(390px, 100%);
  border-radius: 12px;
  border-color: #e1e8f5;
  box-shadow: 0 4px 16px #263e6810;
}
.answer-card-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 24px;
}
.answer-card-heading > span {
  display: flex;
  align-items: center;
  gap: 7px;
  color: #596fbb;
  font-size: 0.84rem;
}
.answer-card-heading small {
  color: #8995aa;
  font-size: 0.68rem;
  font-weight: 400;
}
.answer-content {
  color: #4e607b;
  font-size: 0.94rem;
  line-height: 1.75;
  overflow-wrap: anywhere;
}
.markdown-body :deep(> :first-child) {
  margin-top: 0;
}
.markdown-body :deep(> :last-child) {
  margin-bottom: 0;
}
.markdown-body :deep(p) {
  margin: 0.55em 0;
}
.markdown-body :deep(h1),
.markdown-body :deep(h2),
.markdown-body :deep(h3),
.markdown-body :deep(h4) {
  margin: 0.9em 0 0.45em;
  color: #2f4162;
  font-weight: 600;
  line-height: 1.45;
}
.markdown-body :deep(h1) { font-size: 1.16rem; }
.markdown-body :deep(h2) { font-size: 1.08rem; }
.markdown-body :deep(h3) { font-size: 1rem; }
.markdown-body :deep(h4) { font-size: 0.95rem; }
.markdown-body :deep(ul),
.markdown-body :deep(ol) {
  margin: 0.5em 0;
  padding-left: 1.4em;
}
.markdown-body :deep(li) {
  margin: 0.22em 0;
}
.markdown-body :deep(strong) {
  color: #2c3e5e;
  font-weight: 600;
}
.markdown-body :deep(a) {
  color: #4f67c8;
  text-decoration: underline;
  text-underline-offset: 2px;
}
.markdown-body :deep(blockquote) {
  margin: 0.65em 0;
  padding: 6px 12px;
  border-left: 3px solid #8ea2e0;
  background: #f5f8ff;
  color: #556683;
  border-radius: 0 6px 6px 0;
}
.markdown-body :deep(code) {
  padding: 1px 5px;
  border-radius: 4px;
  background: #eef2fb;
  color: #3a4f7a;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.86em;
}
.markdown-body :deep(pre) {
  margin: 0.7em 0;
  padding: 10px 12px;
  border-radius: 8px;
  background: #f4f7fc;
  border: 1px solid #e1e8f5;
  overflow-x: auto;
  line-height: 1.55;
}
.markdown-body :deep(pre code) {
  padding: 0;
  background: transparent;
  font-size: 0.85rem;
}
.markdown-body :deep(table) {
  display: block;
  width: 100%;
  margin: 0.7em 0;
  border-collapse: collapse;
  overflow-x: auto;
  font-size: 0.88rem;
}
.markdown-body :deep(th),
.markdown-body :deep(td) {
  padding: 6px 10px;
  border: 1px solid #dce5f4;
  text-align: left;
  white-space: nowrap;
}
.markdown-body :deep(th) {
  background: #f3f6fd;
  color: #36496b;
  font-weight: 600;
}
.markdown-body :deep(hr) {
  margin: 0.8em 0;
  border: none;
  border-top: 1px solid #e3eaf6;
}
.answer-placeholder {
  color: #8d9ab0;
  font-size: 0.82rem;
}
.stream-cursor {
  color: #7185d7;
  animation: cursor-blink 1s steps(2, start) infinite;
}
.answer-card-error {
  border-color: #efd1d6;
}
.stream-error {
  margin-top: 10px;
  color: #b95564;
  font-size: 0.82rem;
}
@keyframes cursor-blink {
  to {
    opacity: 0;
  }
}
@media (prefers-reduced-motion: reduce) {
  .stream-cursor {
    animation: none;
  }
}
.naive-suggestions {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin: 26px auto 0;
  max-width: 350px;
}
.naive-chat-ticket {
  margin-top: 12px;
}
.naive-chat-ticket p {
  margin: 10px 0;
  white-space: pre-wrap;
}
.naive-guide-card {
  margin-bottom: 16px;
}
.naive-guide-card p {
  line-height: 1.8;
  color: #7b879b;
}
.contact-human {
  margin-top: 16px;
}
.transfer-hint {
  margin-bottom: 20px;
}
.draft-confirm-card {
  border-color: #c8d6f5;
  background: #fbfcff;
}
.draft-order-lock {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 8px 12px;
  margin-bottom: 12px;
  border-radius: 8px;
  background: #f1f5fd;
  color: #36496b;
  font-size: 0.86rem;
}
.lock-tag {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: #596fbb;
  font-size: 0.76rem;
}
.draft-label {
  display: block;
  margin-bottom: 6px;
  color: #4e607b;
  font-size: 0.82rem;
  font-weight: 600;
}
.draft-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 10px;
  margin-top: 12px;
}
.draft-processing p {
  margin: 0;
  color: #4e607b;
  font-size: 0.88rem;
  white-space: pre-wrap;
}
.run-control-bar {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px dashed #e3ebf7;
}
.stopped-tag {
  margin: 8px 0 0;
  color: #7c899f;
  font-size: 0.76rem;
}
</style>
