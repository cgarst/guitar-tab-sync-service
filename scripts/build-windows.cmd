@echo off
rem Build the Windows desktop app (NSIS installer), install it and start it:
rem scripts\build-windows.cmd [--version X.Y.Z] [--no-run] [--no-install]
rem Run it on x64 Windows. Installs what is missing with winget: Python 3.12 or newer, Node 22, Rust (MSVC toolchain)
rem and the Visual Studio 2026 C++ build tools (the stem separator's ONNX Runtime needs them). Windows may ask for permission.
rem Installing closes a running Tab Sync, which stops its jobs. --no-run does not start it; --no-install only builds.
setlocal EnableExtensions DisableDelayedExpansion
set "DESKTOP=%~dp0..\desktop"
set "RUN=1"
set "INSTALL=1"
set "ARGS="

rem Take out our options; the rest go to desktop\build.py.
:next_arg
if "%~1"=="" goto args_done
if "%~1"=="--no-run" (set "RUN=0") else if "%~1"=="--no-install" (set "INSTALL=0") else set ARGS=%ARGS% %1
shift
goto next_arg
:args_done

cd /d "%DESKTOP%" || exit /b 1
set "PYTHONUTF8=1"
rem An installer changes PATH for new shells only, so also look where each one puts its programs.
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"

call :find_python && goto have_python
call :winget_install Python.Python.3.12 || exit /b 1
call :find_python && goto have_python
call :still_missing "Python 3.12"
exit /b 1
:have_python

call :node_ok && goto have_node
call :winget_install OpenJS.NodeJS.22 || exit /b 1
set "PATH=%ProgramFiles%\nodejs;%PATH%"
call :node_ok && goto have_node
call :still_missing "Node 22"
exit /b 1
:have_node

call :msvc_ok && goto have_msvc
call :winget_install Microsoft.VisualStudio.BuildTools --override "--passive --wait --norestart --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended" || exit /b 1
call :msvc_ok && goto have_msvc
echo The C++ build tools are still missing: add "Desktop development with C++" to Visual Studio 2026 in the Visual Studio Installer >&2
exit /b 1
:have_msvc

where cargo >nul 2>&1 && goto have_rust
set "PATH=%PATH%;%USERPROFILE%\.cargo\bin"
where cargo >nul 2>&1 && goto have_rust
call :winget_install Rustlang.Rustup || exit /b 1
where rustup >nul 2>&1 || (call :still_missing Rust & exit /b 1)
call rustup default stable-msvc || exit /b 1
where cargo >nul 2>&1 || (call :still_missing Rust & exit /b 1)
:have_rust

call npm ci || exit /b 1
call "%PYTHON%" fetch_runtime.py || exit /b 1
call "%PYTHON%" smoke.py || exit /b 1
call "%PYTHON%" build.py %ARGS% || exit /b 1

if "%INSTALL%"=="0" exit /b 0

rem build.py leaves exactly one installer.
set "INSTALLER="
for %%F in (src-tauri\target\release\bundle\nsis\*.exe) do set "INSTALLER=%%~fF"
if not defined INSTALLER (
  echo No installer was found in desktop\src-tauri\target\release\bundle\nsis >&2
  exit /b 1
)
call :app_running || goto closed
echo Closing Tab Sync...
taskkill /IM tab-sync.exe >nul 2>&1
rem Wait 5 seconds. "timeout" fails when input is redirected.
ping -n 6 127.0.0.1 >nul
taskkill /F /T /IM tab-sync.exe >nul 2>&1
:closed
echo Installing Tab Sync...
rem Silent, for the current user.
start "" /wait "%INSTALLER%" /S || exit /b 1
set "APP=%LOCALAPPDATA%\Tab Sync\tab-sync.exe"
if not exist "%APP%" (
  echo Installed, but "%APP%" was not found, so it was not started >&2
  exit /b 1
)
echo Installed "%APP%"
if "%RUN%"=="1" start "" "%APP%"
exit /b 0

:app_running
tasklist /FI "IMAGENAME eq tab-sync.exe" | "%SystemRoot%\System32\find.exe" /I "tab-sync.exe" >nul
exit /b

rem python.org installs "python"; "python3" is often only the Microsoft Store stub.
:find_python
call :try_python python && exit /b 0
call :try_python python3 && exit /b 0
call :try_python "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" && exit /b 0
call :try_python "%ProgramFiles%\Python312\python.exe"
exit /b

:try_python
call "%~1" -c "import sys; sys.exit(sys.version_info < (3, 12))" >nul 2>&1 || exit /b 1
set "PYTHON=%~1"
exit /b 0

:node_ok
where npm >nul 2>&1 || exit /b 1
call node -e "process.exit(parseInt(process.versions.node) < 22 ? 1 : 0)" >nul 2>&1
exit /b

:msvc_ok
if not exist "%VSWHERE%" exit /b 1
rem vswhere prints nothing when no installation has the tools.
"%VSWHERE%" -products * -version [18.0,) -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath | "%SystemRoot%\System32\findstr.exe" . >nul
exit /b

rem winget_install ID [more winget options]
:winget_install
where winget >nul 2>&1 || (echo %1 is missing, and winget ^(App Installer^) is needed to install it >&2 & exit /b 1)
echo installing %1
rem winget also fails when there is nothing to do; the checks after each install decide.
call winget install --exact --id %1 --source winget --accept-package-agreements --accept-source-agreements %2 %3
exit /b 0

:still_missing
echo %~1 is still not usable. If it was just installed, open a new Command Prompt and run this script again. >&2
exit /b 0
