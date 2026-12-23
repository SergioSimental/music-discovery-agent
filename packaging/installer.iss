; Music Scout's Windows installer (Inno Setup 7; 6 works too). packaging/build.ps1 builds it after PyInstaller:
;
;     iscc /DAppVersion=1.0.0 packaging\installer.iss      ->  dist\MusicScout-Setup-1.0.0.exe
;
; - Installs for the current Windows account only: no administrator rights, nothing for other users.
; - Installing a newer version over an older one updates it in place. Your data lives in
;   %APPDATA%\Music Scout, which the installer never touches; only the uninstaller can remove it, and only if
;   you say so.
; - Music Scout is asked to quit before its files are replaced or removed (Music Scout.exe --quit).
; - Never change AppGuid: Windows uses it to know an update is the same app.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#define AppGuid "10B36AB7-93C1-4AFB-A5AA-8339E370195B"
#define AppExe "Music Scout.exe"
#define AppUserModelID "MusicScout.MusicScout"
#define Repo "https://github.com/SergioSimental/music-discovery-agent"

[Setup]
AppId={{{#AppGuid}}
AppName=Music Scout
AppVersion={#AppVersion}
AppVerName=Music Scout {#AppVersion}
AppPublisher=Sergio Simental
AppPublisherURL={#Repo}
AppSupportURL={#Repo}/issues
AppUpdatesURL={#Repo}/releases
DefaultDirName={autopf}\Music Scout
PrivilegesRequired=lowest
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableReadyPage=yes
DisableWelcomePage=no
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
WizardStyle=modern
SetupIconFile=music-scout.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName=Music Scout
CloseApplications=yes
RestartApplications=no
Compression=lzma2/max
SolidCompression=yes
OutputDir=..\dist
OutputBaseFilename=MusicScout-Setup-{#AppVersion}
VersionInfoVersion={#AppVersion}
VersionInfoProductName=Music Scout
VersionInfoDescription=Music Scout setup
SetupLogging=yes

[Messages]
SetupWindowTitle=Setup: %1
WelcomeLabel1=Install Music Scout
WelcomeLabel2=Music Scout finds new artists for you from your Spotify listening and puts them in a playlist.%n%nIt installs for your Windows account only, so it doesn't need administrator rights.
WizardSelectTasks=Shortcuts
SelectTasksDesc=Music Scout is always added to the Start menu.
SelectTasksLabel2=Choose whether to also add a shortcut to the desktop, then click Install.
FinishedHeadingLabel=Music Scout is installed
FinishedLabelNoIcons=Music Scout is installed.
FinishedLabel=You'll find Music Scout in the Start menu.
UninstallAppTitle=Uninstall Music Scout
UninstallAppFullTitle=Uninstall %1
ConfirmUninstall=Uninstall %1 from this computer?%n%nThis removes the app, its shortcuts in the Start menu and on the desktop, its place in your startup apps, its saved Spotify sign-in and your Discogs token (if you added one).%n%nNext, you'll choose whether to keep your data: your listening history, what Music Scout has learned about your taste, your reports and your settings. Your playlists on Spotify stay either way.
UninstalledAll=Music Scout was uninstalled. Its Spotify sign-in, your Discogs token (if you added one) and its place in your startup apps were removed too.%n%nIf you kept your data, it's still in your AppData\Roaming\Music Scout folder.

[Tasks]
Name: "desktopicon"; Description: "Add a shortcut to the desktop"; Flags: unchecked

[InstallDelete]
; An update replaces the whole bundle, so files the new version no longer has don't linger.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\dist\Music Scout\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Music Scout"; Filename: "{app}\{#AppExe}"; AppUserModelID: "{#AppUserModelID}"
Name: "{autodesktop}\Music Scout"; Filename: "{app}\{#AppExe}"; AppUserModelID: "{#AppUserModelID}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "Open Music Scout now"; Flags: postinstall nowait skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}"

[Code]
var
  OldVersion: String;
  DeleteData: Boolean;

function UninstallKey(): String;
begin
  Result := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{{#AppGuid}}_is1';
end;

function IsUpdate(): Boolean;
begin
  Result := OldVersion <> '';
end;

function InitializeSetup(): Boolean;
begin
  if not RegQueryStringValue(HKCU, UninstallKey(), 'DisplayVersion', OldVersion) then
    OldVersion := '';
  Result := True;
end;

procedure InitializeWizard();
begin
  if IsUpdate() then
  begin
    WizardForm.WelcomeLabel1.Caption := 'Update Music Scout';
    WizardForm.WelcomeLabel2.Caption :=
      'Version ' + OldVersion + ' is installed. This updates it to {#AppVersion}.' + #13#10#13#10 +
      'Your settings, listening history, reports and Spotify sign-in are kept.' + #13#10#13#10 +
      'If Music Scout is running, Setup closes it first. You can open it again when the update is done.';
  end;
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  { An update keeps the shortcuts you chose last time. }
  Result := IsUpdate() and (PageID = wpSelectTasks);
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  { There's no "Ready to install" page, so the page before installing says what its button does. }
  if (not IsUpdate()) and (CurPageID = wpSelectTasks) then
    WizardForm.NextButton.Caption := SetupMessage(msgButtonInstall);
  if IsUpdate() and (CurPageID = wpWelcome) then
    WizardForm.NextButton.Caption := 'Update';
  if IsUpdate() and (CurPageID = wpFinished) then
  begin
    WizardForm.FinishedHeadingLabel.Caption := 'Music Scout is updated';
    WizardForm.FinishedLabel.Caption :=
      'Music Scout was updated to {#AppVersion}. Your settings and history were kept.';
  end;
end;

procedure AskRunningCopyToQuit();
var
  Code: Integer;
  Exe: String;
begin
  Exe := ExpandConstant('{app}\{#AppExe}');
  if FileExists(Exe) then
    Exec(Exe, '--quit', '', SW_HIDE, ewWaitUntilTerminated, Code);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  AskRunningCopyToQuit();
  Result := '';
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Code: Integer;
  Args: String;
begin
  if CurUninstallStep = usUninstall then
  begin
    AskRunningCopyToQuit();
    DeleteData := SuppressibleMsgBox(
      'Also delete your Music Scout data?' + #13#10#13#10 +
      'That''s your listening history, what Music Scout has learned about your taste, your reports and your ' +
      'settings. Your playlists on Spotify stay either way.' + #13#10#13#10 +
      'Choose No to keep it: if you install Music Scout again, it carries on where it left off.',
      mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) = IDYES;
    Args := '--uninstall-cleanup';
    if DeleteData then
      Args := Args + ' --delete-data';
    Exec(ExpandConstant('{app}\{#AppExe}'), Args, '', SW_HIDE, ewWaitUntilTerminated, Code);
  end;
end;
