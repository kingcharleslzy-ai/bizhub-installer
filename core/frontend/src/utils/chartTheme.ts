// echarts 统一主题入口：所有图表页面从这一个函数取颜色，不在页面写死。
// 颜色定义在 styles/tokens.css 的 --ds-chart-* 变量里，浅深主题随之切换。
function readToken(name: string, fallback: string): string {
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  return value || fallback
}

export interface ChartTheme {
  /** 柱子：低饱和青/蓝 */
  bar: string
  /** 第二序列柱子 */
  bar2: string
  /** 线：主色 */
  line: string
  /** 多序列色板（4–6 个） */
  palette: string[]
  axis: string
  grid: string
  label: string
  /** 热力图从低到高 */
  heatRange: [string, string]
  /** 导出图片的底色：跟页面底色走，深色模式导出深底 */
  background: string
}

export function chartTheme(): ChartTheme {
  return {
    bar: readToken('--ds-chart-bar', '#7fa8c9'),
    bar2: readToken('--ds-chart-bar-2', '#8fb8ad'),
    line: readToken('--ds-chart-line', '#185fa5'),
    palette: (['--ds-chart-1', '--ds-chart-2', '--ds-chart-3', '--ds-chart-4', '--ds-chart-5', '--ds-chart-6'] as const)
      .map((token, index) => readToken(token, ['#7fa8c9', '#8fb8ad', '#b79af3', '#e3b470', '#efa693', '#a8a396'][index]!)),
    axis: readToken('--ds-chart-axis', '#8a8780'),
    grid: readToken('--ds-chart-grid', 'rgba(0, 0, 0, 0.08)'),
    label: readToken('--ds-chart-label', '#5f5e5a'),
    heatRange: [readToken('--ds-chart-heat-low', '#e6f1fb'), readToken('--ds-chart-heat-high', '#185fa5')],
    background: readToken('--ds-card', '#ffffff'),
  }
}
