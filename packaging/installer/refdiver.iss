; Inno Setup script for the refdiver desktop app (Windows).
; Build with build_installer.ps1 (after build_desktop.ps1). It installs for the current user
; only (no administrator rights) and never touches the library: the data folder
; %APPDATA%\refdiver is created on first use and kept on uninstall.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#define AppName "refdiver"
#define AppPublisher "Krishnaroop Chaudhuri"
#define AppContact "krishnaroop.chaudhuri@colorado.edu"
#define SourceDir "..\..\dist\refdiver"

[Setup]
AppId={{6F1D2C4A-3B7E-4E55-9A0C-5D8B1E2F7A93}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
AppContact={#AppContact}
AppCopyright=Copyright (c) 2026 {#AppPublisher}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
MinVersion=10.0.22000
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
LicenseFile=..\..\LICENSE
SetupIconFile=..\refdiver.ico
UninstallDisplayIcon={app}\refdiver.exe
UninstallDisplayName={#AppName}
OutputDir=..\..\dist\installer
OutputBaseFilename=refdiver-{#AppVersion}-setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\..\THIRD_PARTY_NOTICES.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\refdiver.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\refdiver.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\refdiver.exe"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent

[Code]
const
  ConfigName = 'config.local.toml';

var
  EmailPage: TInputQueryWizardPage;

function DataDir: String;
begin
  Result := ExpandConstant('{userappdata}\refdiver');
end;

function ConfigPath: String;
begin
  Result := DataDir + '\' + ConfigName;
end;

procedure InitializeWizard;
begin
  EmailPage := CreateInputQueryPage(wpSelectTasks, 'Crossref contact address',
    'Where can Crossref reach you?',
    'refdiver looks papers up in the public Crossref database, which asks every client to send ' +
    'a contact address. It is stored only in ' + ConfigName + ' on this computer and sent to ' +
    'Crossref in the request header; nothing else is shared.');
  EmailPage.Add('Email address:', False);
  { /MAILTO=address pre-fills the page and is what a silent install uses. }
  EmailPage.Values[0] := ExpandConstant('{param:MAILTO|}');
end;

function ValidEmail(Email: String): Boolean;
begin
  Result := (Pos('@', Email) > 1) and (Pos('''', Email) = 0) and (Pos(' ', Email) = 0);
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := (EmailPage <> nil) and (PageID = EmailPage.ID) and FileExists(ConfigPath);
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  Email: String;
begin
  Result := True;
  if (EmailPage <> nil) and (CurPageID = EmailPage.ID) then
  begin
    Email := Trim(EmailPage.Values[0]);
    if not ValidEmail(Email) then
    begin
      MsgBox('Please enter a valid email address.', mbError, MB_OK);
      Result := False;
    end;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Text, Email: String;
begin
  Email := Trim(EmailPage.Values[0]);
  { Without a valid address (a silent install without /MAILTO=) nothing is written; the app then
    says which file to create. }
  if (CurStep = ssPostInstall) and not FileExists(ConfigPath) and ValidEmail(Email) then
  begin
    ForceDirectories(DataDir);
    { TOML literal strings (single quotes) take Windows paths as they are. }
    Text := 'onedrive_root = ''' + ExpandConstant('{%USERPROFILE}') + '''' + #13#10 +
            'mailto = ''' + Email + '''' + #13#10 +
            'watched_folders = []' + #13#10;
    SaveStringToFile(ConfigPath, Text, False);
  end;
end;
