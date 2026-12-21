/** 参考 new_ad_web 的 VAxios：实例、拦截器、transform、按次请求选项分层，以及 401 并发单飞无感刷新。 */
import axios, { AxiosHeaders, type AxiosInstance, type AxiosRequestConfig, type InternalAxiosRequestConfig } from 'axios';
import { getRefreshToken, setRefreshToken, setToken } from '../../token';
import type { CreateAxiosOptions, RequestOptions } from './types';

type ConfigWithOptions = AxiosRequestConfig & {
  requestOptions?: RequestOptions;
  _retried?: boolean;
};

// 认证类自身接口返回 401 时绝不触发自动刷新，防止刷新接口自身 401 陷入无限递归。
const SKIP_REFRESH_PATHS = ['/auth/login', '/auth/refresh', '/auth/logout'];

export class VAxios {
  private instance: AxiosInstance;
  // 单飞锁（Singleflight）：同一时刻多个并发请求触发 401 时共享同一次 /auth/refresh 请求。
  private refreshPromise: Promise<string> | null = null;

  constructor(private options: CreateAxiosOptions) {
    const { transform: _transform, requestOptions: _requestOptions, ...defaults } = options;
    this.instance = axios.create(defaults);
    this.instance.interceptors.request.use((config) => {
      const requestOptions = (config as InternalAxiosRequestConfig & ConfigWithOptions).requestOptions || {};
      return this.options.transform?.requestInterceptors?.(config, requestOptions) || config;
    });
  }

  getAxios(): AxiosInstance { return this.instance; }

  private shouldAttemptRefresh(error: unknown, config: ConfigWithOptions, opt: RequestOptions): boolean {
    if (!axios.isAxiosError(error) || error.response?.status !== 401) return false;
    if (opt.withToken === false || config._retried) return false;
    if (!getRefreshToken()) return false;
    const url = config.url || '';
    return !SKIP_REFRESH_PATHS.some((path) => url === path || url.endsWith(path));
  }

  private refreshAccessToken(): Promise<string> {
    if (!this.refreshPromise) {
      const refreshToken = getRefreshToken();
      this.refreshPromise = this.instance
        .post('/auth/refresh', { refresh_token: refreshToken }, {
          requestOptions: { withToken: false },
          _retried: true,
        } as ConfigWithOptions)
        .then((response) => {
          const payload = response.data?.data;
          if (response.data?.code !== 200 || !payload?.access_token) {
            throw new Error(response.data?.message || '刷新令牌失败');
          }
          setToken(payload.access_token);
          if (payload.refresh_token) setRefreshToken(payload.refresh_token);
          return payload.access_token as string;
        })
        .finally(() => {
          this.refreshPromise = null;
        });
    }
    return this.refreshPromise;
  }

  async request<T>(config: AxiosRequestConfig, options?: RequestOptions): Promise<T> {
    const opt = { ...this.options.requestOptions, ...options };
    // 只复制顶层配置，保留 AbortSignal、FormData 等对象原有类型。
    const prepared: ConfigWithOptions = this.options.transform?.beforeRequestHook?.({ ...config }, opt) || { ...config };
    try {
      const response = await this.instance.request({ ...prepared, requestOptions: opt } as ConfigWithOptions);
      const hook = this.options.transform?.transformRequestData;
      return (hook ? hook(response, opt) : response.data) as T;
    } catch (error) {
      let finalError: unknown = error;
      if (this.shouldAttemptRefresh(error, prepared, opt)) {
        try {
          const newAccessToken = await this.refreshAccessToken();
          const retryHeaders = AxiosHeaders.from(prepared.headers as AxiosHeaders | Record<string, string> | undefined);
          retryHeaders.set('Authorization', `Bearer ${newAccessToken}`);
          const retryResponse = await this.instance.request({
            ...prepared,
            headers: retryHeaders,
            requestOptions: opt,
            _retried: true,
          } as ConfigWithOptions);
          const hook = this.options.transform?.transformRequestData;
          return (hook ? hook(retryResponse, opt) : retryResponse.data) as T;
        } catch (refreshOrRetryError) {
          finalError = refreshOrRetryError;
        }
      }
      const normalized = await this.options.transform?.responseInterceptorsCatch?.(finalError) || finalError;
      if (opt.isShowErrorMessage && typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('app:api-error', { detail: normalized instanceof Error ? normalized.message : '请求失败' }));
      }
      throw normalized;
    }
  }

  get<T>(config: AxiosRequestConfig, options?: RequestOptions) { return this.request<T>({ ...config, method: 'GET' }, options); }
  post<T>(config: AxiosRequestConfig, options?: RequestOptions) { return this.request<T>({ ...config, method: 'POST' }, options); }
  patch<T>(config: AxiosRequestConfig, options?: RequestOptions) { return this.request<T>({ ...config, method: 'PATCH' }, options); }
  delete<T>(config: AxiosRequestConfig, options?: RequestOptions) { return this.request<T>({ ...config, method: 'DELETE' }, options); }
}
