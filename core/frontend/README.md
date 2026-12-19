# 管理端前端

Vue / TypeScript 管理端 PWA，正式入口 `/app/`，共用组件在 `shared-frontend/`。员工端已于 2026-11-30 退役。

## 开发与验证

先按根目录 [当前规则](../CURRENT_RULES.md) 创建并准备独立 worktree，确认 `status=ready`。依赖由 `prepare_bizhub_worktree.py` 复用锁匹配缓存，不在普通 worktree 内直接运行 `npm install` 或 `npm ci`。

在准备后的 `frontend/` 中按任务使用：

```sh
npm run dev
npm run type-check
npm run build
```

正式页面、数据和更新生命周期见 [管理端访问与更新合同](../docs/current-contracts/management-access.md)，视觉变量与组件边界见 [设计系统](../docs/current-contracts/frontend-design-system.md)。

## 构建与发布

Vite 保留默认 `500 kB` chunk 提示；`manualChunks` 用于隔离 ECharts / zrender / vue-echarts，不以增大阈值隐藏后续业务包膨胀。

生产发布统一走 [当前规则第 6 节](../CURRENT_RULES.md#6-提交和发布)：可信 Mac/CI 构建管理端与员工端并生成校验包，正式机只验证、切换与回读产物。
