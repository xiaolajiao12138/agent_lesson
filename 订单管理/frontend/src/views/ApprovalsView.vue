<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { NAlert, NAvatar, NButton, NEmpty, NForm, NInput, NModal, NSelect, NTimeline, NTimelineItem } from "naive-ui";
import { auth } from "../stores/auth";
import { api } from "../api";
import type { Ticket } from "../types";
import { dateTime, eventLabels, reviewLabels } from "../utils/format";
import Icon from "../components/Icon.vue";
import StatusBadge from "../components/StatusBadge.vue";

const q = ref("");
const rows = ref<Ticket[]>([]);
const statusFilter = ref("");
const statusOptions = computed(() => [
  { label: "全部状态", value: "" },
  ...Object.entries(reviewLabels).map(([value, label]) => ({ value, label })),
]);
const filteredRows = computed(() =>
  rows.value.filter(ticket => !statusFilter.value || ticket.status === statusFilter.value)
);

function rejectionReason(ticket: Ticket): string {
  const event = [...ticket.events].reverse().find(item => item.action === "rejected");
  return event?.note.replace(/^工单审批拒绝，原因：/, "").trim() || "未记录";
}
const selected = ref<Ticket | null>(null);
const loading = ref(false);
const errorText = ref("");
const notFound = ref(false);
let generation = 0;

async function load() {
  const input = q.value.trim();
  rows.value = [];
  // 转人工后展示的是 TKT- 编号，详情接口使用原始工单 ID。
  const code = /^TKT-([0-9a-f]{32})$/i.exec(input);
  const id = code ? code[1]!.toLowerCase() : input;
  const current = ++generation;
  selected.value = null;
  errorText.value = "";
  notFound.value = false;
  loading.value = true;
  try {
    if (!input) {
      const tickets = await api.tickets();
      if (current === generation) rows.value = tickets;
      return;
    }
    const ticket = await api.ticket(id);
    if (current === generation) {
      rows.value = ticket ? [ticket] : [];
      selected.value = ticket;
      notFound.value = ticket === null;
    }
  } catch (error) {
    if (current !== generation) return;
    if (error instanceof Error && "code" in error && error.code === 404) {
      notFound.value = true;
      return;
    }
    errorText.value = error instanceof Error ? error.message : "工单查询失败";
  } finally {
    if (current === generation) loading.value = false;
  }
}
const reviewing = ref<Ticket | null>(null);
const note = ref("");
const busy = ref(false);
const reviewError = ref("");

function openReview(ticket: Ticket) {
  reviewing.value = ticket;
  note.value = "";
  reviewError.value = "";
}

async function submitReview(decision: "approved" | "rejected") {
  const ticket = reviewing.value;
  if (!ticket || busy.value) return;
  const tenantId = auth.user?.tenant_id;
  if (!tenantId) {
    reviewError.value = "无法获取当前店铺，请重新登录";
    return;
  }
  const opinion = note.value.trim();
  if (decision === "rejected" && !opinion) {
    reviewError.value = "请填写驳回原因";
    return;
  }

  busy.value = true;
  reviewError.value = "";
  try {
    const updated = await api.review({
      ticket_id: ticket.id,
      tenant_id: tenantId,
      reject_reason: decision === "rejected" ? opinion : "",
      version: ticket.version,
    });
    rows.value = rows.value.map(row => row.id === updated.id ? updated : row);
    if (selected.value?.id === updated.id) selected.value = updated;
    reviewing.value = null;
  } catch (error) {
    reviewError.value = error instanceof Error ? error.message : "审批失败，请重试";
    if (error instanceof Error && "code" in error && error.code === 409) await load();
  } finally {
    busy.value = false;
  }
}

onMounted(load);
</script>

<template>
  <div class="page-heading">
    <div>
      <h1>审批中心</h1>
      <p>查看人工服务申请及审批进度。</p>
    </div>
  </div>
  <NForm class="approval-search" @submit.prevent="load">
    <NInput v-model:value="q" placeholder="输入工单编号或工单 ID" clearable
      :input-props="{ 'aria-label': '工单编号或工单 ID' }" />
    <NButton type="primary" attr-type="submit">查询</NButton>
  </NForm>
  <div class="status-filter">
    <label id="ticket-status-label">工单状态</label>
    <NSelect v-model:value="statusFilter" :options="statusOptions" aria-labelledby="ticket-status-label"
      @update:value="selected = null" />
  </div>
  <NAlert v-if="errorText" type="error">{{ errorText }}</NAlert>
  <p v-else-if="loading" role="status">正在查询工单…</p>
  <div v-if="filteredRows.length" class="ticket-list">
    <table aria-label="工单列表">
      <thead><tr><th>工单编号</th><th>客户问题</th><th>申请人</th><th>提交时间</th><th>状态</th><th>驳回原因</th><th>操作</th></tr></thead>
      <tbody><tr v-for="row in filteredRows" :key="row.id">
        <td>{{ row.code }}</td><td>{{ row.question }}</td><td>{{ row.customer_name }}</td>
        <td>{{ dateTime(row.created_at) }}</td><td><StatusBadge :status="row.status" /></td>
        <td class="reject-reason">{{ row.status === "rejected" ? rejectionReason(row) : "—" }}</td>
        <td><NButton text @click="selected = row">详情</NButton>
          <NButton v-if="auth.user?.role === 'admin' && row.status === 'pending_review'"
            text type="primary" @click="openReview(row)">审批</NButton></td>
      </tr></tbody>
    </table>
  </div>
  <NModal :show="!!reviewing" preset="card" title="审批工单" style="width: min(460px, 94vw)"
    :closable="!busy" :mask-closable="!busy" :close-on-esc="!busy"
    @update:show="show => { if (!show && !busy) reviewing = null }">
    <template v-if="reviewing">
      <small>{{ reviewing.code }}</small>
      <p>{{ reviewing.question }}</p>
      <label>驳回理由（驳回时必填）
        <NInput v-model:value="note" type="textarea" :maxlength="1000" :disabled="busy" />
      </label>
      <NAlert v-if="reviewError" type="error">{{ reviewError }}</NAlert>
      <div class="review-actions">
        <NButton :disabled="busy" @click="submitReview('rejected')">驳回</NButton>
        <NButton type="primary" :loading="busy" :disabled="busy" @click="submitReview('approved')">通过</NButton>
      </div>
    </template>
  </NModal>
    <article v-if="selected" class="approval-detail">
      <header class="approval-detail-header">
        <div>
          <span class="eyebrow">APPLICATION DETAILS</span>
          <h2>服务申请详情</h2>
          <p>{{ selected.code }}</p>
        </div>
        <StatusBadge :status="selected.status" />
      </header>
      <div class="approval-detail-content">
        <div class="applicant-info">
          <NAvatar round>{{ selected.customer_name.slice(0, 1) }}</NAvatar>
          <div>
            <strong>{{ selected.customer_name }}</strong
            ><small>提交于 {{ dateTime(selected.created_at) }}</small>
          </div>
        </div>
        <section class="detail-section">
          <h3><Icon name="chat" :size="18" />客户问题</h3>
          <div class="question-block">{{ selected.question }}</div>
        </section>
        <section class="detail-section">
          <h3><Icon name="box" :size="18" />关联订单</h3>
          <p>{{ selected.order_id || "此申请未关联具体订单" }}</p>
        </section>
        <section class="detail-section">
          <h3><Icon name="clock" :size="18" />处理记录</h3>
          <p v-if="selected.status === 'rejected'" class="reject-reason">驳回原因：{{ rejectionReason(selected) }}</p>
          <NTimeline>
            <NTimelineItem
              v-for="(event, index) in selected.events"
              :key="index"
              :title="eventLabels[event.action] || event.action"
              :time="dateTime(event.created_at)"
              :type="event.action === 'created' ? 'info' : 'success'"
            >
              <div class="event-content">
                {{ event.actor }} · {{ event.note }}
              </div>
            </NTimelineItem>
          </NTimeline>
        </section>
      </div>
    </article>
    <NEmpty v-if="!filteredRows.length && !loading && !errorText"
      :description="notFound ? '未查到可查看的工单，请核对完整编号' : statusFilter ? '暂无符合状态筛选的工单' : '暂无可查看的工单'" />
</template>

<style scoped>
.event-content { white-space: pre-wrap; }
.status-filter { display: flex; align-items: center; gap: 12px; margin-top: 12px; }
.status-filter .n-select { width: 150px; }
.reject-reason { overflow-wrap: anywhere; white-space: pre-wrap; min-width: 120px; max-width: 250px; }
.ticket-list { overflow-x: auto; background: white; border-radius: 10px; margin: 16px 0; }
table { border-collapse: collapse; width: 100%; min-width: 680px; text-align: left; }
th, td { padding: 12px; border-bottom: 1px solid #e5e9ef; }
th { background: #f7f9fc; }
td:first-child, td:nth-child(2) { overflow-wrap: anywhere; max-width: 250px; }
td:last-child { white-space: nowrap; }
td button + button { margin-left: 12px; }
.review-actions { display: flex; justify-content: flex-end; gap: 10px; margin-top: 16px; }
</style>
