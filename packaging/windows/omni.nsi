; The Omni installer for Windows. Built by build.py, which passes
; VERSION, BUNDLE, EXAMPLES_REMOVE, REPO and OUTPUT.
;
; Per-user, like Python's default: no administrator prompt.

Unicode true
SetCompressor /SOLID lzma
RequestExecutionLevel user
ManifestDPIAware true

!include MUI2.nsh
!include LogicLib.nsh
!include FileFunc.nsh
!include WinVer.nsh
!include x64.nsh

!define UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\Omni"
!define VERB_KEY "Software\Classes\SystemFileAssociations\.om\shell\OmniRun"

Name "Omni ${VERSION}"
OutFile "${OUTPUT}"
InstallDir "$LOCALAPPDATA\Programs\Omni"
InstallDirRegKey HKCU "Software\Omni" "InstallDir"
VIProductVersion "${VERSION}.0"
VIAddVersionKey ProductName "Omni"
VIAddVersionKey ProductVersion "${VERSION}"
VIAddVersionKey FileVersion "${VERSION}"
VIAddVersionKey FileDescription "Omni installer"
VIAddVersionKey LegalCopyright "See LICENSE"

!define MUI_ABORTWARNING
!define MUI_WELCOMEPAGE_TITLE "Install Omni ${VERSION}"
!define MUI_WELCOMEPAGE_TEXT "This installs the Omni programming language for your user account. It needs no administrator rights and nothing else installed first.$\r$\n$\r$\nClick Next to continue."
!define MUI_COMPONENTSPAGE_SMALLDESC
!define MUI_FINISHPAGE_TITLE "Omni is installed"
!define MUI_FINISHPAGE_TEXT "Open a new terminal and type:$\r$\n$\r$\n    omni --version$\r$\n$\r$\nTerminals that were already open will not find omni until you reopen them."
!define MUI_FINISHPAGE_LINK "Read the Omni manual"
!define MUI_FINISHPAGE_LINK_LOCATION "https://github.com/minjaezekiel/omni/blob/main/docs/manual.md"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "${REPO}\LICENSE"
!insertmacro MUI_PAGE_COMPONENTS
!define MUI_PAGE_CUSTOMFUNCTION_LEAVE CheckDirectory
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

Function .onInit
  ${IfNot} ${AtLeastWin10}
  ${OrIfNot} ${RunningX64}
    MessageBox MB_ICONSTOP "Omni needs 64-bit Windows 10 or later." /SD IDOK
    SetErrorLevel 2
    Quit
  ${EndIf}
FunctionEnd

; Uninstalling removes whole folders, so never install among files that
; are not Omni's.
Function CheckDirectory
  ${IfNot} ${FileExists} "$INSTDIR\omni.exe"
    ${DirState} "$INSTDIR" $0
    ${If} $0 = 1
      MessageBox MB_ICONEXCLAMATION "$INSTDIR already contains other files. Please choose an empty or new folder." /SD IDOK
      Abort
    ${EndIf}
  ${EndIf}
FunctionEnd

Section "Omni (required)" SecOmni
  SectionIn RO
  Call CheckDirectory

  ; An upgrade must not leave the previous version's libraries behind.
  RMDir /r "$INSTDIR\_internal"
  SetOutPath "$INSTDIR"
  File /r "${BUNDLE}\*.*"
  File "${REPO}\LICENSE"

  ; `opm`, the package manager, is the same executable under a second
  ; name — `omni_entry.py` dispatches on the name it was invoked under.
  ; A **copy**, where install.sh and the .pkg make a symlink: a symlink
  ; on Windows needs either administrator rights or Developer Mode, and
  ; this installer deliberately asks for neither. The copy is only the
  ; PyInstaller bootstrapper; the payload it loads stays in `_internal`
  ; and is not duplicated.
  Delete "$INSTDIR\opm.exe"
  CopyFiles /SILENT "$INSTDIR\omni.exe" "$INSTDIR\opm.exe"

  DetailPrint "Checking that omni runs..."
  nsExec::ExecToLog '"$INSTDIR\omni.exe" --version'
  Pop $0
  ${If} $0 != "0"
    MessageBox MB_ICONSTOP "Omni was copied to $INSTDIR but does not start (code $0). Antivirus software may have blocked it." /SD IDOK
    SetErrorLevel 3
    Abort
  ${EndIf}

  ; The same check for the second name, because the dispatch that makes
  ; it work reads `argv[0]` and nothing else would notice it failing.
  nsExec::ExecToLog '"$INSTDIR\opm.exe" --help'
  Pop $0
  ${If} $0 != "0"
    MessageBox MB_ICONEXCLAMATION "Omni is installed, but 'opm' (the package manager) does not start. Use 'omni' as normal and report this." /SD IDOK
  ${EndIf}

  WriteUninstaller "$INSTDIR\uninstall.exe"
  WriteRegStr HKCU "Software\Omni" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayName" "Omni ${VERSION}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "Publisher" "Omni"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayIcon" "$INSTDIR\omni.exe"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKCU "${UNINSTALL_KEY}" "QuietUninstallString" '"$INSTDIR\uninstall.exe" /S'
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoRepair" 1
  ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "EstimatedSize" $0
SectionEnd

Section "Add omni to PATH" SecPath
  nsExec::ExecToLog '"$INSTDIR\omni.exe" --installer-path add "$INSTDIR"'
  Pop $0
  ${If} $0 != "0"
    MessageBox MB_ICONEXCLAMATION "Omni is installed, but could not be added to PATH. Add $INSTDIR yourself to use omni from any terminal." /SD IDOK
  ${EndIf}
SectionEnd

Section "Start Menu shortcut" SecStart
  ; A shortcut starts in whatever SetOutPath last named.
  SetOutPath "$DOCUMENTS"
  CreateShortcut "$SMPROGRAMS\Omni Command Prompt.lnk" "$SYSDIR\cmd.exe" '/k set "PATH=$INSTDIR;%PATH%" && omni --version && omni --help' "$INSTDIR\omni.exe"
SectionEnd

Section "Run .om files from the right-click menu" SecVerb
  WriteRegStr HKCU "${VERB_KEY}" "" "Run with Omni"
  WriteRegStr HKCU "${VERB_KEY}" "Icon" "$INSTDIR\omni.exe"
  WriteRegStr HKCU "${VERB_KEY}\command" "" '"$SYSDIR\cmd.exe" /k ""$INSTDIR\omni.exe" run "%1""'
SectionEnd

Section "Example programs" SecExamples
  SetOutPath "$INSTDIR\examples"
  File "${REPO}\examples\*.om"
  SetOutPath "$INSTDIR\examples\helpers"
  File /r "${REPO}\examples\helpers\*.*"
SectionEnd

!insertmacro MUI_FUNCTION_DESCRIPTION_BEGIN
  !insertmacro MUI_DESCRIPTION_TEXT ${SecOmni} "The compiler, interpreter and standard library."
  !insertmacro MUI_DESCRIPTION_TEXT ${SecPath} "Lets you type 'omni' in any terminal. Recommended."
  !insertmacro MUI_DESCRIPTION_TEXT ${SecStart} "A command prompt with omni ready to use."
  !insertmacro MUI_DESCRIPTION_TEXT ${SecVerb} "Adds 'Run with Omni' when you right-click an .om file."
  !insertmacro MUI_DESCRIPTION_TEXT ${SecExamples} "Small programs that show the language."
!insertmacro MUI_FUNCTION_DESCRIPTION_END

Section "Uninstall"
  ; PATH first, while the program that edits it still exists.
  nsExec::ExecToLog '"$INSTDIR\omni.exe" --installer-path remove "$INSTDIR"'
  Pop $0

  Delete "$SMPROGRAMS\Omni Command Prompt.lnk"
  DeleteRegKey HKCU "${VERB_KEY}"
  DeleteRegKey HKCU "${UNINSTALL_KEY}"
  DeleteRegKey HKCU "Software\Omni"

  ; Named one by one, so programs saved beside the examples survive.
  !include "${EXAMPLES_REMOVE}"
  RMDir /r "$INSTDIR\_internal"
  Delete "$INSTDIR\omni.exe"
  Delete "$INSTDIR\opm.exe"
  Delete "$INSTDIR\LICENSE"
  Delete "$INSTDIR\uninstall.exe"
  RMDir "$INSTDIR"
SectionEnd
