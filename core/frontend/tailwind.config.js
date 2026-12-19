// 官方零件（frappe-ui）的样式：照官方预设，只改三处。规矩见 docs/current-contracts/frontend-design-system.md。
// 1. 表单插件改成“按类名”：只给官方零件自己的输入框上样式，不接管我们页面里的原生下拉、输入框。
// 2. 只扫官方零件的源码：我们的页面不写 Tailwind 类名，样子照旧用 tokens.css 的设计变量，免得类名撞上。
// 3. 字号对到我们的六级（12 / 13 / 15 / 16 / 22 / 28）：官方的 14 变 15，17 变 16，18、20、24 变 22。
import forms from '@tailwindcss/forms'
import preset, { content } from 'frappe-ui/tailwind'

const size = (px, letterSpacing = '0.02em') => [px, { lineHeight: '1.35', letterSpacing, fontWeight: 420 }]

/** @type {import('tailwindcss').Config} */
export default {
  presets: [{ ...preset, plugins: preset.plugins.map((plugin) => (plugin === forms ? forms({ strategy: 'class' }) : plugin)) }],
  content,
  theme: {
    extend: {
      fontSize: {
        base: size('15px'),
        xl: size('16px'),
        '2xl': size('22px', '0.005em'),
        '3xl': size('22px', '0.005em'),
        '4xl': size('22px', '0.005em'),
      },
    },
  },
}
