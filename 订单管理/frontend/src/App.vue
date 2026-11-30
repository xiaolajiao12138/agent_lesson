<script setup lang="ts">
import { onMounted, onUnmounted } from 'vue';
import { NConfigProvider, NGlobalStyle, zhCN, dateZhCN } from 'naive-ui';
import { useRouter } from 'vue-router';
import { notify } from './stores/notice';
import { logout } from './stores/auth';
import { themeOverrides } from './ui/theme';
const router = useRouter();
const expired = () => { logout(); router.replace('/login'); notify('登录已失效，请重新登录', 'error'); };
const apiError = (event: Event) => notify((event as CustomEvent<string>).detail, 'error');
onMounted(() => { window.addEventListener('app:unauthorized', expired); window.addEventListener('app:api-error', apiError); });
onUnmounted(() => { window.removeEventListener('app:unauthorized', expired); window.removeEventListener('app:api-error', apiError); });
</script>
<template>
  <NConfigProvider :locale="zhCN" :date-locale="dateZhCN" :theme-overrides="themeOverrides">
    <NGlobalStyle />
    <RouterView />
  </NConfigProvider>
</template>
