<script setup lang="ts">
import { computed, h, onMounted, ref } from "vue";
import { api } from "../api";
import type { OrderListPage, OrderListRow } from "../types";
import { money, orderLabels } from "../utils/format";
import {
  NAlert,
  NButton,
  NCard,
  NDataTable,
  NDescriptions,
  NDescriptionsItem,
  NEmpty,
  NForm,
  NInput,
  NPagination,
  NSelect,
  NSpace,
  NStatistic,
} from "naive-ui";
import type { DataTableColumns } from "naive-ui";
import Icon from "../components/Icon.vue";
import StatusBadge from "../components/StatusBadge.vue";
import Modal from "../components/Modal.vue";
const result = ref<OrderListPage>({ item: [], total: 0, page: 1, page_size: 8 });
const q = ref(""),
  status = ref(""),
  loading = ref(false),
  errorText = ref(""),
  selected = ref<OrderListRow | null>(null);
const totalAmount = computed(() =>
  {
    let total = 0;
    for (const row of result.value.item) {
      const amount = row.money.trim();
      if (!/^-?\d+(\.\d{1,2})?$/.test(amount)) return null;
      total += Math.round(Number(amount) * 100);
      if (!Number.isSafeInteger(total)) return null;
    }
    return total;
  },
);
const paidCount = computed(
  () => result.value.item.filter((item) => ["paid", "待发货"].includes(item.status)).length,
);
let generation = 0;
async function load(page = 1) {
  const current = ++generation;
  loading.value = true;
  errorText.value = "";
  try {
    const data = await api.orders({
      order: q.value,
      status: status.value,
      page,
      page_size: 8,
    });
    if (current === generation) result.value = data;
  } catch (error) {
    if (current === generation) {
      errorText.value = error instanceof Error ? error.message : "加载失败";
    }
  } finally {
    if (current === generation) loading.value = false;
  }
}
onMounted(() => load());

// Naive UI 表格只负责展示当前页，筛选与翻页仍然请求真实后端。
const statusOptions = computed(() => [
  { label: "全部订单状态", value: "" },
  ...Object.entries(orderLabels).map(([value, label]) => ({ label, value })),
]);
const columns: DataTableColumns<OrderListRow> = [
  { title: "订单号", key: "order" },
  { title: "客户账号", key: "username" },
  { title: "订单金额", key: "money" },
  { title: "订单状态", key: "status", render: (row) => h(StatusBadge, { status: row.status }) },
  {
    title: "操作",
    key: "actions",
    render: (row) => h(
      NButton,
      { text: true, type: "primary", onClick: () => { selected.value = row; } },
      { default: () => "查看详情" },
    ),
  },
];
function resetFilters() {
  q.value = "";
  status.value = "";
  load();
}
</script>

<template>
  <div class="page-heading">
    <div>
      <div class="eyebrow">ORDER MANAGEMENT</div>
      <h1>订单查询</h1>
      <p>按订单号和状态查询订单。</p>
    </div>
    <NButton :loading="loading" @click="load(result.page)"
      ><template #icon><Icon name="refresh" :size="17" /></template
      >刷新数据</NButton
    >
  </div>
  <div class="stats-grid">
    <NCard
      ><NStatistic label="查询结果" :value="result.total"
        ><template #suffix><small>笔订单</small></template></NStatistic
      ></NCard
    >
    <NCard
      ><NStatistic label="本页待发货" :value="paidCount"
        ><template #suffix><small>笔待跟进</small></template></NStatistic
      ></NCard
    >
    <NCard
      ><NStatistic label="本页订单金额">{{
        totalAmount === null ? "—" : money(totalAmount)
      }}</NStatistic></NCard
    >
  </div>
  <NCard title="订单列表" class="orders-table-card">
    <template #header-extra
      ><span class="muted">共 {{ result.total }} 条记录</span></template
    >
    <NForm class="naive-filter" @submit.prevent="load()">
      <NInput
        v-model:value="q"
        clearable
        placeholder="请输入订单号"
        :input-props="{ 'aria-label': '搜索订单' }"
        class="order-search"
      >
        <template #prefix><Icon name="search" :size="18" /></template>
      </NInput>
      <NSelect
        v-model:value="status"
        :options="statusOptions"
        aria-label="订单状态"
        class="order-status"
        @update:value="load()"
      />
      <NSpace :wrap="false"
        ><NButton type="primary" attr-type="submit" :loading="loading"
          >查询订单</NButton
        ><NButton @click="resetFilters">重置</NButton></NSpace
      >
    </NForm>
    <NAlert
      v-if="errorText"
      type="error"
      title="暂时无法加载订单"
      class="table-error"
    >
      {{ errorText
      }}<NButton size="small" class="retry-button" @click="load()"
        >重新加载</NButton
      >
    </NAlert>
    <NDataTable
      v-else
      :columns="columns"
      :data="result.item"
      :loading="loading"
      :row-key="(row) => row.id"
      :bordered="false"
      :scroll-x="875"
    >
      <template #empty
        ><NEmpty description="没有找到相关订单，请调整关键词或订单状态"
      /></template>
    </NDataTable>
    <div class="naive-pagination">
      <span class="muted">每页 {{ result.page_size }} 条</span
      ><NPagination
        :page="result.page"
        :item-count="result.total"
        :page-size="result.page_size"
        :disabled="loading"
        @update:page="load"
      />
    </div>
  </NCard>
  <div class="page-footnote">
    <Icon
      name="shield"
      :size="15"
    />订单查询用于核对信息，服务申请请前往审批中心处理。
  </div>
  <Modal v-if="selected" title="订单详情" @close="selected = null">
    <NDescriptions bordered :column="1">
      <NDescriptionsItem label="订单号">{{ selected.order }}</NDescriptionsItem>
      <NDescriptionsItem label="客户账号">{{ selected.username }}</NDescriptionsItem>
      <NDescriptionsItem label="订单金额">{{ selected.money }}</NDescriptionsItem>
      <NDescriptionsItem label="订单状态"><StatusBadge :status="selected.status" /></NDescriptionsItem>
    </NDescriptions>
  </Modal>
</template>

<style scoped>
.naive-filter {
  display: flex;
  gap: 12px;
  margin-bottom: 20px;
}
.order-search {
  flex: 1;
}
.order-status {
  width: 180px;
}
.naive-pagination {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: 20px;
}
.table-error {
  margin: 20px 0;
}
.retry-button {
  margin-left: 12px;
}
</style>
