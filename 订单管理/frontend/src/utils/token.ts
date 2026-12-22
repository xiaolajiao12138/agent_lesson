/** 仅保存应用登录双 Token（Access + Refresh）。大模型 API Key 绝不能放在这里或任何 VITE_ 变量中。 */
const key = 'order-management:access-token';
const refreshKey = 'order-management:refresh-token';

export function getToken(): string { return typeof localStorage === 'undefined' ? '' : localStorage.getItem(key) || ''; }
export function setToken(token: string): void { localStorage.setItem(key, token); }
export function getRefreshToken(): string { return typeof localStorage === 'undefined' ? '' : localStorage.getItem(refreshKey) || ''; }
export function setRefreshToken(token: string): void { localStorage.setItem(refreshKey, token); }
export function clearRefreshToken(): void { if (typeof localStorage !== 'undefined') localStorage.removeItem(refreshKey); }
export function clearToken(): void {
  if (typeof localStorage !== 'undefined') {
    localStorage.removeItem(key);
    localStorage.removeItem(refreshKey);
  }
}

/** 一次性迁移：只移除旧版体验数据，保留真实 Token 和其他应用的数据。 */
export function removeLegacyPreviewData(storage: Storage): void {
  try {
    const versionKey = 'order-management:cache-version';
    if (storage.getItem(versionKey) === '2') return;
    const obsoleteKeys = Array.from({ length: storage.length }, (_, index) => storage.key(index))
      .filter((item): item is string => item !== null && (
        item === 'order-management:demo:v1' || item.startsWith('order-management:chat:')
      ));
    for (const item of obsoleteKeys) storage.removeItem(item);
    if (storage.getItem(key)?.startsWith('demo:')) {
      storage.removeItem(key);
      storage.removeItem('order-management:user');
    }
    storage.setItem(versionKey, '2');
  } catch {
    // 浏览器禁止存储时，清理失败不应阻塞页面启动。
  }
}
