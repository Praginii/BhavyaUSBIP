[Setup]
AppName=BhavyaUSBIP
AppVersion=5.6.1
AppVerName=BhavyaUSBIP 5.6.1
AppPublisher=Bhavya Solutions
AppPublisherURL=https://usbip-c0060.web.app
AppSupportURL=https://usbip-c0060.web.app
AppUpdatesURL=https://usbip-c0060.web.app
DefaultDirName={commonpf64}\BhavyaUSBIP
DefaultGroupName=BhavyaUSBIP
UninstallDisplayIcon={app}\BhavyaUSBIP.exe
Compression=lzma2
SolidCompression=yes
OutputDir=Output
OutputBaseFilename=BhavyaUSBIP_Setup_v5.6.1
SetupIconFile=app.ico
PrivilegesRequired=admin
PrivilegesRequiredOverridesAllowed=
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
WizardStyle=modern
DisableDirPage=yes
DisableProgramGroupPage=yes
ShowLanguageDialog=no
LanguageDetectionMethod=none
VersionInfoVersion=5.6.1.0
VersionInfoCompany=Bhavya Solutions
VersionInfoDescription=BhavyaUSBIP Setup
VersionInfoCopyright=Copyright 2024 Pravin Verma
VersionInfoProductName=BhavyaUSBIP
VersionInfoProductVersion=5.6.1.0

[Files]
Source: "dist\561\BhavyaUSBIP\BhavyaUSBIP.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "dist\561\BhavyaUSBIP\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "cloudflared.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "cloudflared.exe"; DestDir: "{localappdata}\BhavyaUSBIP"; Flags: ignoreversion
Source: "prereqs\usbipd-win.msi"; DestDir: "{app}\prereqs"; Flags: ignoreversion
Source: "prereqs\usbip_installer.exe"; DestDir: "{app}\prereqs"; Flags: ignoreversion
Source: "prereqs\UsbDk_x64.msi"; DestDir: "{app}\prereqs"; Flags: ignoreversion
Source: "prereqs\libusb-1.0.dll"; DestDir: "{app}\prereqs"; Flags: ignoreversion
Source: "prereqs\libusb-1.0.dll"; DestDir: "{app}"; Flags: ignoreversion
Source: "prereqs\usbipd-win.msi"; DestDir: "{tmp}"; Flags: deleteafterinstall
Source: "prereqs\usbip_installer.exe"; DestDir: "{tmp}"; Flags: deleteafterinstall
Source: "prereqs\UsbDk_x64.msi"; DestDir: "{tmp}"; Flags: deleteafterinstall

[Icons]
Name: "{group}\BhavyaUSBIP"; Filename: "{app}\BhavyaUSBIP.exe"
Name: "{autodesktop}\BhavyaUSBIP"; Filename: "{app}\BhavyaUSBIP.exe"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop icon"; GroupDescription: "Additional icons:"

[Run]
Filename: "msiexec.exe"; Parameters: "/i ""{tmp}\usbipd-win.msi"" /qn"; StatusMsg: "Installing Server Drivers (usbipd-win)..."; Flags: waituntilterminated; Check: NeedsUsbipdWin
Filename: "{tmp}\usbip_installer.exe"; Parameters: "/VERYSILENT"; StatusMsg: "Installing Client Drivers (usbip)..."; Flags: waituntilterminated; Check: NeedsUsbipClient
Filename: "msiexec.exe"; Parameters: "/i ""{tmp}\UsbDk_x64.msi"" /qn /norestart"; StatusMsg: "Installing BhavyaWire UsbDk Capture Driver..."; Flags: waituntilterminated; Check: NeedsUsbDk
Filename: "{app}\BhavyaUSBIP.exe"; Description: "Launch BhavyaUSBIP"; Flags: nowait postinstall runascurrentuser

[Code]
function NeedsUsbipdWin(): Boolean;
begin
  if FileExists(ExpandConstant('{commonpf64}\usbipd-win\usbipd.exe')) or 
     FileExists(ExpandConstant('{commonpf32}\usbipd-win\usbipd.exe')) or
     FileExists('C:\Program Files\usbipd-win\usbipd.exe') then
    Result := False
  else
    Result := True;
end;

function NeedsUsbipClient(): Boolean;
begin
  if FileExists(ExpandConstant('{commonpf64}\USBip\usbip.exe')) or 
     FileExists(ExpandConstant('{commonpf32}\USBip\usbip.exe')) or
     FileExists('C:\Program Files\USBip\usbip.exe') then
    Result := False
  else
    Result := True;
end;

function NeedsUsbDk(): Boolean;
begin
  if FileExists('C:\Program Files\UsbDk Runtime Library\UsbDkController.exe') or
     FileExists('C:\Windows\System32\drivers\UsbDk.sys') then
    Result := False
  else
    Result := True;
end;
