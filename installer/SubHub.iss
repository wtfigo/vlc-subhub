; SubHub for VLC: Windows setup (Inno Setup 6).
; Build: installer\build.ps1 -Setup   (or GitHub Actions on every release tag)
;
; Installs for the current user only (no admin rights):
;   %APPDATA%\vlc\lua\extensions\subhub.lua
;   %APPDATA%\vlc\lua\extensions\subhub\bin\SubHub.exe (+ _internal)   no Python needed
; Keeps the user's settings and keys (services.json, data\) on update and on uninstall.
;
; SECURITY: no downloads, except winget for ffmpeg when the user checks that box.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{B51B036F-C202-40FD-B3E4-7D72251C2061}
AppName=SubHub for VLC
AppVersion={#AppVersion}
AppVerName=SubHub {#AppVersion}
AppPublisher=RDP
AppSupportURL=https://github.com/wtfigo/vlc-subhub
DefaultDirName={userappdata}\vlc\lua\extensions\subhub
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableReadyPage=no
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\build
OutputBaseFilename=SubHub-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName=SubHub for VLC
UninstallDisplayIcon={app}\bin\SubHub.exe
CloseApplications=yes
RestartApplications=no
SetupLogging=yes

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"
Name: "he"; MessagesFile: "compiler:Languages\Hebrew.isl"

[CustomMessages]
en.TaskAutostart=Start the SubHub helper when Windows starts (recommended: no black window in VLC)
he.TaskAutostart=הפעל את העוזר של SubHub בכניסה ל-Windows (מומלץ: בלי חלון שחור ב-VLC)
en.TaskFfmpeg=Install ffmpeg with winget (for subtitles inside the video and sync)
he.TaskFfmpeg=התקן ffmpeg עם winget (לכתוביות שבתוך הסרט ולסנכרון)
en.OpenSettings=Open SubHub Settings (add keys later if you want: free sources work now)
he.OpenSettings=פתח את ההגדרות של SubHub (מפתחות אפשר להוסיף אחר כך: מקורות חינמיים עובדים כבר עכשיו)
en.NoVlc=VLC was not found on this computer. SubHub is an extension for VLC 3.%n%nInstall anyway?
he.NoVlc=VLC לא נמצא במחשב. SubHub הוא תוסף ל-VLC 3.%n%nלהתקין בכל זאת?
en.InstallingFfmpeg=Installing ffmpeg with winget...
he.InstallingFfmpeg=מתקין ffmpeg עם winget...
en.Finished=Restart VLC, then open View > SubHub - subtitle search.
he.Finished=הפעל מחדש את VLC, ואז פתח View > SubHub - subtitle search.

[Tasks]
Name: "autostart"; Description: "{cm:TaskAutostart}"
Name: "ffmpeg"; Description: "{cm:TaskFfmpeg}"; Flags: unchecked; Check: WingetAvailable

[Dirs]
Name: "{app}\data"

[Files]
Source: "..\subhub.lua"; DestDir: "{userappdata}\vlc\lua\extensions"; Flags: ignoreversion
Source: "..\build\dist\SubHub\*"; DestDir: "{app}\bin"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\VERSION"; DestDir: "{app}"; Flags: ignoreversion

[InstallDelete]
; Old files of the bundled program (a new build can have other file names).
Type: filesandordirs; Name: "{app}\bin\_internal"

[Icons]
Name: "{userprograms}\SubHub\SubHub Settings"; Filename: "{app}\bin\SubHub.exe"; Parameters: "--settings"; WorkingDir: "{app}"
Name: "{userprograms}\SubHub\Uninstall SubHub"; Filename: "{uninstallexe}"
Name: "{userstartup}\SubHub helper"; Filename: "{app}\bin\SubHub.exe"; Parameters: "--serve --resident"; WorkingDir: "{app}"; Tasks: autostart

[Run]
Filename: "{app}\bin\SubHub.exe"; Parameters: "--serve --resident"; WorkingDir: "{app}"; Flags: nowait; Tasks: autostart
Filename: "{code:WingetPath}"; Parameters: "install -e --id Gyan.FFmpeg --scope user --accept-package-agreements --accept-source-agreements"; StatusMsg: "{cm:InstallingFfmpeg}"; Flags: waituntilterminated; Tasks: ffmpeg
Filename: "{app}\bin\SubHub.exe"; Parameters: "--settings"; WorkingDir: "{app}"; Description: "{cm:OpenSettings}"; Flags: postinstall nowait skipifsilent

[UninstallDelete]
Type: files; Name: "{app}\data\helper.alive"
Type: files; Name: "{app}\data\helper.lock"
Type: filesandordirs; Name: "{app}\bin"

[Code]
function WingetPath(Param: String): String;
begin
  Result := ExpandConstant('{localappdata}\Microsoft\WindowsApps\winget.exe');
end;

function WingetAvailable: Boolean;
begin
  Result := FileExists(WingetPath(''));
end;

function VlcFound: Boolean;
begin
  Result := RegKeyExists(HKLM, 'SOFTWARE\VideoLAN\VLC') or
            RegKeyExists(HKCU, 'SOFTWARE\VideoLAN\VLC') or
            FileExists(ExpandConstant('{commonpf64}\VideoLAN\VLC\vlc.exe')) or
            FileExists(ExpandConstant('{commonpf32}\VideoLAN\VLC\vlc.exe'));
end;

function InitializeSetup: Boolean;
begin
  Result := True;
  if not VlcFound then
    Result := MsgBox(CustomMessage('NoVlc'), mbConfirmation, MB_YESNO) = IDYES;
end;

{ Ask the running helper to stop (the same "stop" file that SubHub uses), so
  that SubHub.exe is not in use while files are copied or removed. }
procedure StopHelper;
var
  Data, StopFile: String;
  I: Integer;
begin
  Data := ExpandConstant('{app}\data');
  if not FileExists(Data + '\helper.alive') then exit;
  ForceDirectories(Data + '\queue');
  StopFile := Data + '\queue\stop';
  SaveStringToFile(StopFile, '', False);
  for I := 1 to 30 do
  begin
    if not FileExists(Data + '\helper.alive') then break;
    Sleep(200);
  end;
  { Remove it at once: a new helper must not stop because of an old file. }
  DeleteFile(StopFile);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopHelper;
  Result := '';
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
    StopHelper;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if CurPageID = wpFinished then
    WizardForm.FinishedLabel.Caption := WizardForm.FinishedLabel.Caption + #13#10#13#10 + CustomMessage('Finished');
end;
