import type { GlobalThemeOverrides } from 'naive-ui';

/** 页面组件和独立消息共用主题，后续可在这里统一调整颜色与圆角。 */
export const themeOverrides: GlobalThemeOverrides = {
  common: {
    primaryColor: '#4363ef', primaryColorHover: '#5b77f4', primaryColorPressed: '#334dd1',
    borderRadius: '7px', fontFamily: '"Segoe UI", "Microsoft YaHei", sans-serif', bodyColor: '#f4f6fa',
  },
};
