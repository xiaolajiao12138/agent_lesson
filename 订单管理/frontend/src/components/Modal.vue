<script setup lang="ts">
import { NModal } from 'naive-ui';

const props = defineProps<{ title: string; wide?: boolean; busy?: boolean }>();
const emit = defineEmits<{ close: [] }>();
// NModal 管理遮罩、焦点和滚动；业务提交期间统一阻止关闭。
function close() { if (!props.busy) emit('close'); }
</script>

<template>
  <NModal
    :show="true" preset="card" :title="title"
    :style="{ width: wide ? '650px' : '500px', maxWidth: 'calc(100vw - 48px)' }"
    :bordered="false" :closable="!busy" :mask-closable="!busy" :close-on-esc="!busy"
    role="dialog" :aria-label="title"
    @update:show="value => { if (!value) close(); }"
  ><slot /></NModal>
</template>
