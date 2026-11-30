import { createDiscreteApi, zhCN } from 'naive-ui';
import type { MessageApi } from 'naive-ui';
import { themeOverrides } from '../ui/theme';

let message: MessageApi | undefined;
/** 独立消息 API 可在组件和 Axios 错误处理处调用，首次使用时才创建。 */
export function notify(text: string, kind: 'success' | 'error' = 'success') {
  message ??= createDiscreteApi(['message'], { configProviderProps: { locale: zhCN, themeOverrides } }).message;
  message[kind](text, { duration: 4500, closable: true });
}
export function showError(error: unknown) { notify(error instanceof Error ? error.message : '操作失败，请重试', 'error'); }
