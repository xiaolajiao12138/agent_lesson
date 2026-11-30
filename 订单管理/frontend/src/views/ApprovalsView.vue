<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { NAlert, NAvatar, NButton, NCard, NEmpty, NForm, NFormItem, NInput, NPagination, NSpace, NSpin, NTabPane, NTabs, NTimeline, NTimelineItem } from 'naive-ui';
import { api } from '../api';
import type { Order, Ticket } from '../types';
import { dateTime, eventLabels, money } from '../utils/format';
import { notify, showError } from '../stores/notice';
import Icon from '../components/Icon.vue';
import StatusBadge from '../components/StatusBadge.vue';
import Modal from '../components/Modal.vue';
const tickets = ref<Ticket[]>([]), total = ref(0), page = ref(1), selected = ref<Ticket | null>(null), order = ref<Order | null>(null);
const status = ref('pending_review'), q = ref(''), loading = ref(false), errorText = ref('');
const decision = ref<'approved' | 'rejected' | null>(null), note = ref(''), reviewing = ref(false);
// 确认框固定操作目标，不能随迟到的列表刷新改变。
const reviewTarget = ref<{ id: string; version: number; code: string } | null>(null);
const tabs = [ { label: '待审批', value: 'pending_review' }, { label: '已通过', value: 'approved' }, { label: '已拒绝', value: 'rejected' }, { label: '全部申请', value: '' } ];
let selectionGeneration = 0, loadGeneration = 0;
async function selectTicket(ticket: Ticket) {
  const generation = ++selectionGeneration; selected.value = ticket; order.value = null;
  if (ticket.order_id) { try { const data = await api.order(ticket.order_id); if (generation === selectionGeneration) order.value = data; } catch (error) { if (generation === selectionGeneration) showError(error); } }
}
async function load(nextPage = 1) {
  const generation = ++loadGeneration; loading.value = true; errorText.value = '';
  try {
    const data = await api.approvals({ status: status.value, q: q.value, page: nextPage, page_size: 6 });
    if (generation !== loadGeneration) return;
    tickets.value = data.items; total.value = data.total; page.value = data.page;
    if (data.items.length) await selectTicket(data.items.find(item => item.id === selected.value?.id) || data.items[0]!);
    else { ++selectionGeneration; selected.value = null; order.value = null; }
  } catch (error) { if (generation === loadGeneration) errorText.value = error instanceof Error ? error.message : '加载失败'; }
  finally { if (generation === loadGeneration) loading.value = false; }
}
function openReview(value: 'approved' | 'rejected') {
  if (!selected.value) return;
  reviewTarget.value = { id: selected.value.id, version: selected.value.version, code: selected.value.code };
  decision.value = value; note.value = '';
}
async function review() {
  if (!reviewTarget.value || !decision.value || reviewing.value) return;
  const target = reviewTarget.value;
  reviewing.value = true;
  try {
    await api.review(target.id, { decision: decision.value, note: note.value.trim(), version: target.version });
    notify(decision.value === 'approved' ? '申请已通过，处理意见已记录' : '申请已拒绝，处理意见已记录');
    decision.value = null; await load(page.value);
  } catch (error) { showError(error); } finally { reviewing.value = false; }
}
onMounted(() => load());
</script>

<template>
  <div class="page-heading">
    <div><div class="eyebrow">SERVICE APPROVALS</div><h1>审批中心</h1><p>集中处理客户的人工服务申请，记录每一次审核与反馈。</p></div>
    <NButton :loading="loading" @click="load(page)"><template #icon><Icon name="refresh" :size="17" /></template>刷新申请</NButton>
  </div>
  <section class="approval-workspace">
    <div class="approval-list">
      <div class="naive-approval-tabs">
        <NTabs :value="status" type="line" size="small" :pane-style="{ display: 'none' }" @update:value="value => { status = String(value); load(); }">
          <NTabPane v-for="tab in tabs" :key="tab.value" :name="tab.value" :tab="tab.label" />
        </NTabs>
      </div>
      <NForm class="approval-search" @submit.prevent="load()">
        <NInput v-model:value="q" placeholder="搜索申请号、客户或问题" clearable :input-props="{ 'aria-label': '搜索审批申请' }" />
        <NButton attr-type="submit" :disabled="loading" aria-label="查询申请"><template #icon><Icon name="search" :size="18" /></template></NButton>
      </NForm>
      <div class="list-caption"><span>共 {{ total }} 条服务申请</span><span>最新提交优先</span></div>
      <NSpin :show="loading">
        <div class="naive-ticket-list">
          <NAlert v-if="errorText" type="error" title="加载失败">{{ errorText }}<NButton size="small" class="retry-button" @click="load()">重试</NButton></NAlert>
          <template v-else>
            <NCard v-for="ticket in tickets" :key="ticket.id" size="small" hoverable class="naive-ticket" :class="{ selected: selected?.id === ticket.id }" role="button" tabindex="0" @click="selectTicket(ticket)" @keydown.enter.prevent="selectTicket(ticket)" @keydown.space.prevent="selectTicket(ticket)">
              <div class="approval-item-top"><strong>{{ ticket.code }}</strong><StatusBadge :status="ticket.status" /></div>
              <p class="ticket-question">{{ ticket.question }}</p>
              <div class="approval-item-bottom"><span><NAvatar :size="22" round>{{ ticket.customer_name.slice(0, 1) }}</NAvatar>{{ ticket.customer_name }}</span><small>{{ dateTime(ticket.created_at) }}</small></div>
            </NCard>
            <NEmpty v-if="!tickets.length && !loading" description="暂无此类申请，客户转人工后会出现在这里" class="naive-empty" />
          </template>
        </div>
      </NSpin>
      <div class="approval-pagination"><NPagination :page="page" :item-count="total" :page-size="6" :page-slot="3" :disabled="loading" size="small" @update:page="load" /></div>
    </div>
    <article v-if="selected" class="approval-detail">
      <header class="approval-detail-header"><div><span class="eyebrow">APPLICATION DETAILS</span><h2>服务申请详情</h2><p>{{ selected.code }}</p></div><StatusBadge :status="selected.status" /></header>
      <div class="approval-detail-content">
        <div class="applicant-info"><NAvatar round>{{ selected.customer_name.slice(0, 1) }}</NAvatar><div><strong>{{ selected.customer_name }}</strong><small>提交于 {{ dateTime(selected.created_at) }}</small></div></div>
        <section class="detail-section"><h3><Icon name="chat" :size="18" />客户问题</h3><div class="question-block">{{ selected.question }}</div></section>
        <section class="detail-section">
          <h3><Icon name="box" :size="18" />关联订单</h3>
          <div v-if="order" class="linked-order"><div><strong>{{ order.order_no }}</strong><small>{{ order.items[0]?.name }}</small></div><div class="linked-order-right"><strong>{{ money(order.total_cents) }}</strong><StatusBadge :status="order.status" /></div></div>
          <p v-else class="muted">{{ selected.order_id ? '正在读取关联订单…' : '此申请未关联具体订单' }}</p>
        </section>
        <section class="detail-section">
          <h3><Icon name="clock" :size="18" />处理记录</h3>
          <NTimeline>
            <NTimelineItem v-for="(event, index) in selected.events" :key="index" :title="eventLabels[event.action] || event.action" :time="dateTime(event.created_at)" :type="event.action === 'created' ? 'info' : 'success'">
              <div class="event-content">{{ event.actor }} · {{ event.note }}</div>
            </NTimelineItem>
          </NTimeline>
        </section>
      </div>
      <footer class="approval-actions">
        <span><Icon name="shield" :size="15" />审核意见会同步给申请人</span>
        <NSpace v-if="selected.status === 'pending_review'">
          <NButton type="error" secondary @click="openReview('rejected')">拒绝申请</NButton>
          <NButton type="primary" @click="openReview('approved')"><template #icon><Icon name="check" :size="17" /></template>通过申请</NButton>
        </NSpace>
        <span v-else class="processed-label"><Icon name="check" :size="16" />该申请已处理</span>
      </footer>
    </article>
    <div v-else class="approval-detail approval-placeholder"><NEmpty description="选择一条申请，查看问题、关联订单和处理记录" /></div>
  </section>
  <Modal v-if="decision" :title="decision === 'approved' ? '确认通过申请' : '确认拒绝申请'" :busy="reviewing" @close="decision = null">
    <NForm :disabled="reviewing" @submit.prevent="review">
      <NAlert :type="decision === 'approved' ? 'info' : 'warning'" :show-icon="false">
        {{ decision === 'approved' ? '此操作记录审核结果，不会执行退款或扣款。' : '请说明拒绝原因，帮助客户了解审核结果。' }}
      </NAlert>
      <p class="review-target">本次处理：{{ reviewTarget?.code }}</p>
      <NFormItem label="处理意见" :required="decision === 'rejected'">
        <NInput v-model:value="note" type="textarea" :maxlength="1000" show-count :autosize="{ minRows: 5, maxRows: 8 }" placeholder="填写清晰的处理意见，供客户查看" :input-props="{ 'aria-label': '处理意见' }" />
      </NFormItem>
      <div class="modal-actions">
        <NButton :disabled="reviewing" @click="decision = null">取消</NButton>
        <NButton :type="decision === 'approved' ? 'primary' : 'error'" :loading="reviewing" :disabled="reviewing || (decision === 'rejected' && !note.trim())" attr-type="submit">{{ decision === 'approved' ? '确认通过' : '确认拒绝' }}</NButton>
      </div>
    </NForm>
  </Modal>
</template>

<style scoped>
.naive-approval-tabs { padding: 8px 16px 0; }
.naive-ticket-list { padding: 0 16px; min-height: 100px; }
.naive-ticket { margin-bottom: 12px; cursor: pointer; }
.naive-ticket.selected { border-color: var(--primary); background: #f4f6ff; }
.ticket-question { margin: 14px 0; line-height: 1.7; color: #53627a; overflow-wrap: anywhere; }
.naive-empty { padding: 40px 0; }
.review-target { margin: 18px 0; }
.event-content { white-space: pre-wrap; }
.retry-button { margin-left: 12px; }
</style>
