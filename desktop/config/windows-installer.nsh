; 从旧版 Squirrel 安装平滑迁移到 NSIS：安装前若发现旧程序（%LOCALAPPDATA%\bizhub_desktop），
; 先静默调用它自带的卸载程序，去掉旧程序、旧快捷方式和旧开机自启项。
; 登录信息与偏好在 %APPDATA%\BizHub Desktop，新旧版共用，这里不碰。
!macro customInit
  IfFileExists "$LOCALAPPDATA\bizhub_desktop\Update.exe" 0 bizhub_no_legacy_squirrel
    ExecWait '"$LOCALAPPDATA\bizhub_desktop\Update.exe" --uninstall -s'
  bizhub_no_legacy_squirrel:
!macroend
