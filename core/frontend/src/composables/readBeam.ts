// 去服务器读数时，主区顶上扫过一道绿色读数指示光（样子在 styles/shell.css 的 .main-content.is-reading）。
// 页面里任何一块开始读数都可以叫它；同一时刻连着叫只扫一次。
let last = 0

export function pulseReadBeam(): void {
  const now = Date.now()
  if (now - last < 600) return
  last = now
  const main = document.querySelector<HTMLElement>('.main-content')
  if (!main) return
  main.classList.remove('is-reading')
  void main.offsetWidth
  main.classList.add('is-reading')
}
