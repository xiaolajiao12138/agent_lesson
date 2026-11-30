<script setup lang="ts">
import { NDescriptions, NDescriptionsItem, NDivider, NList, NListItem, NThing } from 'naive-ui';
import type { Order } from '../types';
import { money, dateTime } from '../utils/format';
import StatusBadge from './StatusBadge.vue';
defineProps<{ order: Order }>();
</script>

<template>
  <div class="order-detail">
    <div class="detail-heading"><h3>{{ order.order_no }}</h3><StatusBadge :status="order.status" /></div>
    <NDescriptions bordered :column="2" label-placement="left" size="small">
      <NDescriptionsItem label="客户姓名">{{ order.customer_name }}</NDescriptionsItem>
      <NDescriptionsItem label="联系电话">{{ order.phone }}</NDescriptionsItem>
      <NDescriptionsItem label="创建时间">{{ dateTime(order.created_at) }}</NDescriptionsItem>
      <NDescriptionsItem label="物流单号">{{ order.tracking_no || '暂无物流信息' }}</NDescriptionsItem>
      <NDescriptionsItem label="收货地址" :span="2">{{ order.address }}</NDescriptionsItem>
    </NDescriptions>
    <NDivider title-placement="left">订单商品</NDivider>
    <NList>
      <NListItem v-for="item in order.items" :key="item.sku">
        <NThing :title="item.name" :description="`${item.sku} · 数量 ${item.quantity}`" />
        <template #suffix>{{ money(item.price_cents * item.quantity) }}</template>
      </NListItem>
    </NList>
    <div class="total-row"><span>订单金额</span><strong>{{ money(order.total_cents) }}</strong></div>
  </div>
</template>
