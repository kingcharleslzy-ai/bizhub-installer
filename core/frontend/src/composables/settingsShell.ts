import type { InjectionKey, Ref } from 'vue'
import type { PwaNotificationState } from '@bizhub-shared/pwaNotifications'

export const settingsShellKey: InjectionKey<{
  logout: () => Promise<void>
  notificationState: Ref<PwaNotificationState>
  openNotificationSettings: () => void
}> = Symbol('settingsShell')
