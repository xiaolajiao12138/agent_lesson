<script setup lang="ts">
import { NTag } from 'naive-ui';
import type { TagProps } from 'naive-ui';
import { orderLabels, reviewLabels } from '../utils/format';
import type { OrderStatus, ReviewStatus } from '../types';
defineProps<{ status: OrderStatus | ReviewStatus }>();
const labels: Record<string, string> = { ...orderLabels, ...reviewLabels };
const colors: Record<OrderStatus | ReviewStatus, TagProps['type']> = {
  pending_payment: 'warning', paid: 'info', shipped: 'info', completed: 'success', cancelled: 'default',
  pending_review: 'warning', approved: 'success', rejected: 'error',
};
</script>
<template><NTag :type="colors[status]" size="small" round :bordered="false">{{ labels[status] || status }}</NTag></template>
