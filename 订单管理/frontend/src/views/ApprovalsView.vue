<script setup lang="ts">
import { onMounted, ref } from "vue";
import { NAlert, NAvatar, NButton, NEmpty, NForm, NInput, NTimeline, NTimelineItem } from "naive-ui";
import { api } from "../api";
import type { Ticket } from "../types";
import { dateTime, eventLabels } from "../utils/format";
import Icon from "../components/Icon.vue";
import StatusBadge from "../components/StatusBadge.vue";

const q = ref("");
const rows = ref<Ticket[]>([]);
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
onMounted(load);
</script>

<template>
  <div class="page-heading">
    <div>
      <h1>审批中心</h1>
      <p>输入转人工后获得的工单编号，查看申请详情和处理进度。</p>
    </div>
  </div>
  <NForm class="approval-search" @submit.prevent="load">
    <NInput v-model:value="q" placeholder="输入工单编号或工单 ID" clearable
      :input-props="{ 'aria-label': '工单编号或工单 ID' }" />
    <NButton type="primary" attr-type="submit">查询</NButton>
  </NForm>
  <NAlert v-if="errorText" type="error">{{ errorText }}</NAlert>
  <p v-else-if="loading" role="status">正在查询工单…</p>
  <ul v-if="rows.length" aria-label="工单列表">
    <li v-for="row in rows" :key="row.id">
      <NButton text @click="selected = row">{{ row.code }} · {{ row.question }}</NButton>
      <StatusBadge :status="row.status" />
    </li>
  </ul>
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
    <NEmpty v-if="!rows.length && !selected && !loading && !errorText"
      :description="notFound ? '未查到可查看的工单，请核对完整编号' : '暂无可查看的工单'" />
</template>

<style scoped>
.event-content { white-space: pre-wrap; }
</style>
