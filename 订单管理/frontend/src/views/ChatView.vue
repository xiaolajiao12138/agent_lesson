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
import Modal from "../components/Modal.vue";
import StatusBadge from "../components/StatusBadge.vue";
import { dateTime } from "../utils/format";
import { renderMarkdown } from "../utils/markdown";
const chat = useChatStore();
const { messages, input, busy, restoring, conversationId, title, conversations } = storeToRefs(chat);
const scroller = ref<HTMLElement | null>(null);
const orders = ref<OrderListRow[]>([]),
  showTransfer = ref(false),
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
const isActive = (generation: number) =>
  mounted &&
  generation === conversationGeneration &&
  auth.user?.id === chatOwnerId &&
  auth.user?.tenant_id === chatOwnerTenantId;
// KeepAlive 切页只停用组件，保留消息并继续接收流；真正卸载时才取消请求。
onDeactivated(() => {
  pageVisible = false;
  if (scroller.value) {
    cachedScrollTop = scroller.value.scrollTop;
    cachedScrollHeight = scroller.value.scrollHeight;
  }
  showTransfer.value = false;
});
onActivated(async () => {
  pageVisible = true;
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
  if (!question || busy.value || restoring.value) return;
  const generation = conversationGeneration;
  const history = messages.value
    .filter((item) => !item.error && !item.streaming)
    .slice(-10)
    .map((item) => ({ role: item.role, content: item.content }));
  messages.value.push({
    id: crypto.randomUUID(),
    role: "user",
    content: question,
  });
  input.value = "";
  busy.value = true;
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
        if (event.type === "conversation") chat.rememberConversation(event.id, event.title);
        else if (event.type === "delta") answerCard.content += event.content;
        else answerCard.progress = event.message;
        scrollBottom();
      },
      controller.signal,
    );
    if (!isActive(generation)) return;
    if (answer.conversation_id && answer.title) {
      chat.rememberConversation(answer.conversation_id, answer.title);
    }
    Object.assign(answerCard, {
      content: answer.message,
      route: answer.route,
      order_id: answer.order_id,
      streaming: false,
    });
  } catch (error) {
    if (!isActive(generation)) return;
    Object.assign(answerCard, {
      streaming: false,
      error: true,
      errorText: error instanceof Error ? error.message : "请求失败，请重试",
    });
  } finally {
    if (answerController === controller) answerController = null;
    if (isActive(generation)) {
      busy.value = false;
      scrollBottom();
    } else if (mounted && generation === conversationGeneration) {
      messages.value = messages.value.filter((item) => item.id !== answerId);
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
  answerController?.abort();
  answerController = null;
  chat.newConversation();
  showTransfer.value = false;
  transferring.value = false;
  cachedScrollTop = 0;
  cachedScrollHeight = 0;
}

async function selectConversation(id: string) {
  ++conversationGeneration;
  showTransfer.value = false;
  cachedScrollTop = 0;
  cachedScrollHeight = 0;
  try {
    await chat.selectConversation(id);
    cachedScrollTop = 0;
    scrollBottom();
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
    <NButton @click="resetChat"
      ><template #icon><Icon name="plus" :size="17" /></template>新对话</NButton
    >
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
                    message.streaming
                      ? message.progress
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
                正在整理回复，请稍候…
              </div>
              <p v-if="message.error" class="stream-error" role="alert">
                {{ message.errorText }}
              </p>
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
      </div>
      <NForm class="chat-composer" @submit.prevent="send()">
        <NInput
          v-model:value="input"
          type="textarea"
          placeholder="输入订单问题，Enter 发送，Shift + Enter 换行…"
          :maxlength="2000"
          :autosize="{ minRows: 2, maxRows: 5 }"
          :disabled="busy || restoring"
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
            :disabled="busy || restoring || !input.trim()"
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
</template>

<style scoped>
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
</style>
