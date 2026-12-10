const path = require("node:path");

const certificateFile = process.env.BIZHUB_WINDOWS_CERTIFICATE_FILE;
const certificatePassword = process.env.BIZHUB_WINDOWS_CERTIFICATE_PASSWORD;
const requireWindowsSigning = process.env.BIZHUB_REQUIRE_WINDOWS_SIGNING === "1";
const windowsSignHook = path.join(__dirname, "scripts", "windows-sign-hook.cjs");
const windowsSignOptions = require("./scripts/windows-sign-options.cjs");

const windowsSigning = requireWindowsSigning || (certificateFile && certificatePassword) || process.env.BIZHUB_WINDOWS_CERTIFICATE_SHA1
  ? {
      ...windowsSignOptions(),
      hookModulePath: windowsSignHook,
    }
  : null;

module.exports = {
  packagerConfig: {
    appBundleId: "com.bizhub.desktop",
    appCategoryType: "public.app-category.business",
    asar: true,
    executableName: "BizHub Desktop",
    // 图标用名片上那个标志（白底黑色 B 形、右上 532 绿方块），macOS 取 icon.icns、Windows 取 icon.ico。
    icon: "assets/icon",
    ...(windowsSigning ? {
      windowsSign: windowsSigning,
    } : {}),
    extendInfo: {
      NSAppTransportSecurity: {
        NSAllowsArbitraryLoads: false,
        NSAllowsLocalNetworking: true,
      },
      NSMicrophoneUsageDescription: "BizHub 桌面端在总监助手按住说话时使用麦克风。",
    },
    extraResource: [
      "config/account-directory.json",
      "config/trusted-connection-keys.json",
      "config/update-channel.json",
    ],
    ignore: [
      // 图标源文件只在打包时用（icon、setupIcon），不进程序包。
      /^\/assets($|\/)/,
      /^\/config($|\/)/,
      /^\/electron-windows-sign\.log$/,
      /^\/forge\.config\.cjs$/,
      /^\/node_modules($|\/)/,
      /^\/out($|\/)/,
      /^\/package-lock\.json$/,
      /^\/README\.md$/,
      /^\/scripts($|\/)/,
      /^\/shell-frontend($|\/)/,
      /^\/test($|\/)/,
      /^\/vendor($|\/)/,
      /^\/vite\.config\.mjs$/,
    ],
  },
  makers: [
    {
      name: "@electron-forge/maker-zip",
      platforms: ["darwin"],
    },
    {
      name: "@electron-forge/maker-squirrel",
      platforms: ["win32"],
      config: {
        name: "bizhub_desktop",
        setupExe: "BizHub-Desktop-Setup-x64.exe",
        setupIcon: "assets/icon.ico",
        noMsi: true,
        ...(windowsSigning ? { windowsSign: windowsSigning } : {}),
      },
    },
  ],
};
