; Instalador do Synote Compara SPED (Inno Setup 6.3 ou mais novo).
;
; O construir.ps1 chama este roteiro sozinho quando encontra o Inno Setup.
; Para compilar à mão, depois de gerar a pasta do programa com o PyInstaller:
;
;   iscc /DOrigem="C:\caminho\da\pasta\SynoteComparaSPED" /DSaida="C:\destino" SynoteComparaSPED.iss
;
; O instalador não pede senha de administrador: instala para o usuário atual
; (ou para todos, se a pessoa escolher essa opção).

#define Nome "Synote Compara SPED"
#define Executavel "SynoteComparaSPED.exe"
#ifndef Versao
  #define Versao "1.0.0"
#endif
#ifndef Origem
  #define Origem "SynoteComparaSPED"
#endif
#ifndef Icone
  #define Icone "synote.ico"
#endif
#ifndef Saida
  #define Saida "."
#endif

[Setup]
AppId={{6E0C1B5A-3F0B-4B63-9C55-2B7C1F0A7D41}
AppName={#Nome}
AppVersion={#Versao}
AppVerName={#Nome} {#Versao}
AppPublisher=Synote
AppCopyright=Hesley
VersionInfoVersion={#Versao}
DefaultDirName={autopf}\Synote\Compara SPED
DefaultGroupName=Synote
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#Saida}
OutputBaseFilename=SynoteComparaSPED-Instalador-{#Versao}
SetupIconFile={#Icone}
UninstallDisplayIcon={app}\{#Executavel}
UninstallDisplayName={#Nome}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Languages]
Name: "ptbr"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "{#Origem}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#Nome}"; Filename: "{app}\{#Executavel}"
Name: "{autodesktop}\{#Nome}"; Filename: "{app}\{#Executavel}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#Executavel}"; Description: "{cm:LaunchProgram,{#Nome}}"; Flags: nowait postinstall skipifsilent
