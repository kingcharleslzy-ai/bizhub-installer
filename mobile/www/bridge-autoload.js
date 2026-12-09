import { installBizHubNativeBridge } from "../native-bridge.js";
installBizHubNativeBridge(window, {
  appVersion: "0.1.0",
  onWorkspaceSwitched: () => {
    window.location.replace("../index.html");
  },
});
