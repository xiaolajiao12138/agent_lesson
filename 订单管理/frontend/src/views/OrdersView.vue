<script setup lang="ts">
import { computed, h, onMounted, ref } from "vue";
import { api } from "../api";
import type { Order, Page } from "../types";
import { dateTime, money, orderLabels } from "../utils/format";
import { showError } from "../stores/notice";
import {
  NAlert,
  NButton,
  NCard,
  NDataTable,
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
import OrderDetail from "../components/OrderDetail.vue";
const result = ref<Page<Order>>({ items: [], total: 0, page: 1, page_size: 8 });
const q = ref(""),
  status = ref(""),
  loading = ref(false),
  errorText = ref(""),
  selected = ref<Order | null>(null);
// const totalAmount = computed(() =>
//   result.value.items.reduce((sum, item) => sum + item.total_cents, 0),
// );
// const paidCount = computed(
//   () => result.value.items.filter((item) => item.status === "paid").length,
// );
let generation = 0;
async function load(page = 1) {
  loading.value = true;
  errorText.value = "";
  try {
    const data = await api.orders({
      order: q.value,
      status: status.value,
      page,
      page_size: 8,
    });
    console.log(data);
    result.value = data;
    loading.value = false;
  } catch (error) {
  } finally {
  }
}
let detailGeneration = 0;
async function openDetail(id: string) {
  const generation = ++detailGeneration;
  try {
    const data = await api.order(id);
    if (generation === detailGeneration) selected.value = data;
  } catch (error) {
    if (generation === detailGeneration) showError(error);
  }
}
function closeDetail() {
  ++detailGeneration;
  selected.value = null;
}
onMounted(() => load());

// Naive UI 表格只负责展示当前页，筛选与翻页仍然请求真实后端。
const statusOptions = computed(() => [
  { label: "全部订单状态", value: "" },
  ...Object.entries(orderLabels).map(([value, label]) => ({ label, value })),
]);
const columns: DataTableColumns<Order> = [
  {
    title: "订单 / 商品",
    key: "order_no",
    minWidth: 220,
    render: (row) =>
      h("div", { class: "order-cell" }, [
        h("div", [
          h("strong", row.order_no),
          h(
            "small",
            `${row.items[0]?.name || "暂无商品"}${row.items.length > 1 ? ` 等 ${row.items.length} 件商品` : ""}`,
          ),
        ]),
      ]),
  },
  {
    title: "客户",
    key: "customer_name",
    minWidth: 140,
    render: (row) =>
      h("div", { class: "customer-cell" }, [
        h("strong", row.customer_name),
        h("small", row.phone),
      ]),
  },
  {
    title: "订单金额",
    key: "total_cents",
    width: 130,
    render: (row) => money(row.total_cents),
  },
  {
    title: "订单状态",
    key: "status",
    width: 115,
    render: (row) => h(StatusBadge, { status: row.status }),
  },
  {
    title: "创建时间",
    key: "created_at",
    width: 170,
    render: (row) => dateTime(row.created_at),
  },
  {
    title: "操作",
    key: "actions",
    width: 100,
    align: "right",
    render: (row) =>
      h(
        NButton,
        { text: true, type: "primary", onClick: () => openDetail(row.id) },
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
      <p>查找订单、核对商品信息，跟进每一笔订单的状态。</p>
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
        money(totalAmount)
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
        placeholder="订单号 / 客户姓名 / 商品名称"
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
      :data="result.items"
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
  <Modal v-if="selected" title="订单详情" wide @close="closeDetail"
    ><OrderDetail :order="selected"
  /></Modal>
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
