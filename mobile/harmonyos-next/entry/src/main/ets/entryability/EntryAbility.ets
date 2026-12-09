import { UIAbility } from '@kit.AbilityKit';
import { window } from '@kit.ArkUI';
import { BizHubHarmonyBridge } from '../bridge/BizHubHarmonyBridge';

export default class EntryAbility extends UIAbility {
  onCreate(): void {
    BizHubHarmonyBridge.shared().attachAbilityContext(this.context);
  }

  onWindowStageCreate(windowStage: window.WindowStage): void {
    windowStage.loadContent('pages/Index');
  }

  onBackground(): void {
    // Release AudioCapturer immediately on background transition to prevent mic indicator persistence
    BizHubHarmonyBridge.shared().voiceRelease();
  }

  onDestroy(): void {
    BizHubHarmonyBridge.shared().voiceRelease();
  }
}
