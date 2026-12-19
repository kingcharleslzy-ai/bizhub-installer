import { setupPwaLifecycle as setupSharedPwaLifecycle } from '@bizhub-shared/pwaLifecycle'

export { isPwaStandalone, requestPwaInstall, setPwaUpdateHold, type PwaInstallResult } from '@bizhub-shared/pwaLifecycle'

export function setupPwaLifecycle() {
  setupSharedPwaLifecycle({
    baseUrl: import.meta.env.BASE_URL,
    appLabel: 'BizHub 工作台',
    enableInstallPrompt: true,
    silentUpdates: true,
    // 电脑端本机留有上次内容（readCacheDiskStore），离线时还能看，只是不能提交。
    offlineText: '当前离线，只能看上次内容，不能提交',
    // 线上换了版本、本页又空闲时自动重新载入（电视大屏从不转后台，原来一直跑旧页面）。
    buildCommit: __BIZHUB_BUILD_COMMIT__,
  })
}
