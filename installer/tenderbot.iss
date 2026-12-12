; Inno Setup script for TenderBot.
; Build: build_installer.bat [version]

#define AppName "TenderBot"
#ifndef AppVersion
  #define AppVersion "1.6.0"
#endif
#define AppPublisher "ALDEN-KORP"
#define AppURL "https://github.com/kisslovecraft/tender-bot"

[Setup]
AppId={{8B1E3E42-6B5A-4C7D-9E21-7F3A5C9D2A10}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL={#AppURL}
AppSupportURL={#AppURL}
AppUpdatesURL={#AppURL}
DefaultDirName={localappdata}\TenderBot
DefaultGroupName=TenderBot
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=TenderBotSetup-{#AppVersion}
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayName={#AppName} {#AppVersion}
LicenseFile=EULA.txt
InfoBeforeFile=INFO.txt

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "Создать ярлык на рабочем столе"; GroupDescription: "Ярлыки:"

[Files]
Source: "..\dist\installer_src\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs

[Icons]
Name: "{group}\Настройка TenderBot"; Filename: "{app}\setup_gui.bat"; WorkingDir: "{app}"
Name: "{group}\Проверка окружения"; Filename: "{app}\check.bat"; WorkingDir: "{app}"
Name: "{group}\Обновить TenderBot"; Filename: "{app}\update.bat"; WorkingDir: "{app}"
Name: "{group}\Диагностика"; Filename: "{app}\doctor.bat"; WorkingDir: "{app}"
Name: "{group}\Удалить TenderBot"; Filename: "{uninstallexe}"
Name: "{autodesktop}\TenderBot"; Filename: "{app}\setup_gui.bat"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\install_all.bat"; Description: "Установить Python, зависимости, задачи (облачный режим)"; Flags: postinstall shellexec skipifsilent
Filename: "{app}\setup_gui.bat"; Description: "Открыть мастер настройки"; Flags: postinstall nowait shellexec skipifsilent unchecked

[UninstallDelete]
Type: filesandordirs; Name: "{app}\.venv"
Type: filesandordirs; Name: "{app}\__pycache__"
Type: filesandordirs; Name: "{app}\updates"

[Code]
function InitializeSetup(): Boolean;
var
  Version: TWindowsVersion;
begin
  GetWindowsVersionEx(Version);
  if Version.Major < 10 then
  begin
    MsgBox('TenderBot требует Windows 10 или 11.', mbError, MB_OK);
    Result := False;
  end
  else
    Result := True;
end;
