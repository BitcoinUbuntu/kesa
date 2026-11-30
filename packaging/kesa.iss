; Inno Setup script: the Windows installer for Kesa.
;
;   iscc /DAppVersion=0.1.0 packaging\kesa.iss
;
; Wraps the PyInstaller one-folder app (dist\Kesa, from packaging\kesa.spec:
; KesaApp.exe, the window, and kesa.exe, the command line) into
; dist\installer\Kesa-<version>-setup.exe. Unsigned for now (README: SmartScreen).
; The install folder always goes on the user's PATH (HKCU, no admin), so `kesa pay`
; works in any new terminal after one double-click; uninstalling takes it off again.
;
; Installs per user into %LOCALAPPDATA%\Programs\Kesa: no admin prompt.
; Uninstalling removes the program only. The user's data - kesa.toml, the
; encrypted key, runs\ (the payment records) and drafts\ in %APPDATA%\Kesa -
; is never touched by the installer or the uninstaller.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
; Tell running programs (new terminals) that PATH changed.
ChangesEnvironment=yes
; A fixed id: an upgrade replaces the installed copy. Never change it.
AppId={{6F1E4B2A-9C3D-4E7F-8A21-5B0D3C9E7A64}
AppName=Kesa
AppVersion={#AppVersion}
AppVerName=Kesa {#AppVersion} (alpha)
AppPublisher=Kesa
AppPublisherURL=https://github.com/BitcoinUbuntu/kesa
AppSupportURL=https://github.com/BitcoinUbuntu/kesa/issues
AppComments=Batch Lightning payouts from your own wallet
DefaultDirName={localappdata}\Programs\Kesa
DefaultGroupName=Kesa
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\dist\installer
OutputBaseFilename=Kesa-{#AppVersion}-setup
SetupIconFile=..\kesa\static\kesa.ico
UninstallDisplayIcon={app}\KesaApp.exe
; A plain risk notice, then the MIT licence word for word (LICENSE itself stays
; pure MIT; tests/test_installer_licence.py keeps the two in step).
LicenseFile=installer-licence.txt
Compression=lzma2
SolidCompression=yes
; windows11: Inno Setup draws its own controls - the classic native checkbox was
; clipped at 150% display scaling.
WizardStyle=modern windows11
; Never while a payout is sending: every live run (the app's, kesa serve's,
; kesa pay's) holds this mutex (kesa/runlock.py RUN_MUTEX), and setup and the
; uninstaller then ask for it to finish - even with /FORCECLOSEAPPLICATIONS.
AppMutex=Kesa-6F1E4B2A-run
; Otherwise an open window is closed first (it closes when idle).
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\Kesa\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Kesa"; Filename: "{app}\KesaApp.exe"
Name: "{autodesktop}\Kesa"; Filename: "{app}\KesaApp.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\KesaApp.exe"; Description: "{cm:LaunchProgram,Kesa}"; Flags: nowait postinstall skipifsilent

[Registry]
; The user's PATH (HKCU, no admin). Appended only when not there already.
Root: HKCU; Subkey: "Environment"; ValueType: expandsz; ValueName: "Path"; \
  ValueData: "{olddata};{app}"; Check: NotOnPath(ExpandConstant('{app}'))

[Code]
function PathHas(Paths, Dir: string): Boolean;
begin
  Result := Pos(';' + Uppercase(Dir) + ';', ';' + Uppercase(Paths) + ';') > 0;
end;

function NotOnPath(Dir: string): Boolean;
var
  Paths: string;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', Paths) then
    Paths := '';
  Result := not PathHas(Paths, Dir);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Paths, Dir: string;
  P: Integer;
begin
  if CurUninstallStep <> usPostUninstall then
    exit;
  if not RegQueryStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', Paths) then
    exit;
  Dir := ExpandConstant('{app}');
  if not PathHas(Paths, Dir) then
    exit;
  Paths := ';' + Paths + ';';
  P := Pos(';' + Uppercase(Dir) + ';', Uppercase(Paths));
  Delete(Paths, P, Length(Dir) + 1);
  Paths := Copy(Paths, 2, Length(Paths) - 2);
  RegWriteExpandStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', Paths);
end;
