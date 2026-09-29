; Inno Setup script for the Windows installer. Built by
; .github/workflows/build.yml from PyInstaller's onedir output
; (dist\1mufSwitcher\, see packaging/antenna_switch.spec):
;   iscc /DAppVersion=X.Y.Z installer\1mufSwitcher.iss
;
; Why an installer at all: a --onefile exe unpacks its whole bundle
; (Python, Tcl/Tk, customtkinter, ...) into %TEMP% on every launch, with
; antivirus scanning each file -- most of the app's startup time. Onedir
; unpacks once, here, at install time.
;
; Per-user install (no admin/UAC prompt): lands in
; %LOCALAPPDATA%\Programs\1mufSwitcher. User data (%APPDATA%\AntennaSwitch\
; config.json: saved devices, hotkeys, band assignments, OmniRig settings)
; lives outside the install dir, so upgrades and uninstalls never touch it.

#ifndef AppVersion
  #define AppVersion "0.0.0-dev"
#endif

[Setup]
; Never change AppId: it's how an upgrade finds the existing install.
AppId={{2AAE36E0-4A3A-4E1E-92D1-B254A7A98DAE}
AppName=1mufSwitcher
AppVersion={#AppVersion}
AppVerName=1mufSwitcher {#AppVersion}
DefaultDirName={autopf}\1mufSwitcher
DefaultGroupName=1mufSwitcher
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=1mufSwitcher-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\1mufSwitcher.exe
; The running app holds files in {app} open; close it before upgrading so
; they can be replaced (it can be relaunched from the last wizard page).
CloseApplications=force
RestartApplications=no

[Tasks]
; Unchecked by default: unlike a tray app, the client opens a window on
; launch. Useful mainly for operators relying on its global hotkeys or
; OmniRig auto-switching being available from sign-in.
Name: "startup"; Description: "Start 1mufSwitcher when I sign in to Windows"; GroupDescription: "Startup:"; Flags: unchecked
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"; Flags: unchecked

[Files]
Source: "..\dist\1mufSwitcher\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[InstallDelete]
; Clear the previous version's bundled libraries first, so a dependency
; dropped in this version can't linger and be picked up by mistake.
Type: filesandordirs; Name: "{app}\_internal"

[Icons]
Name: "{group}\1mufSwitcher"; Filename: "{app}\1mufSwitcher.exe"
Name: "{group}\Uninstall 1mufSwitcher"; Filename: "{uninstallexe}"
Name: "{userstartup}\1mufSwitcher"; Filename: "{app}\1mufSwitcher.exe"; Tasks: startup
Name: "{userdesktop}\1mufSwitcher"; Filename: "{app}\1mufSwitcher.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\1mufSwitcher.exe"; Description: "Start 1mufSwitcher now"; Flags: nowait postinstall skipifsilent
