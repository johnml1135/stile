@echo off
rem Build stile-launcher.exe from launcher.c with the Visual Studio C++ tools: build.cmd [output-directory]
rem The exe imports only kernel32 (no C runtime), so it needs nothing installed on the machine that runs it.
rem The output defaults to ..\bin, where `stile install` and setup read it. Rerun after any change to launcher.c and
rem commit both: this also writes launcher.sha256 (hashes of launcher.c and of the exe) that the tests compare.
setlocal
set "OUT=%~1"
if "%OUT%"=="" set "OUT=%~dp0..\bin"
set "VC="
for %%E in (Community Professional Enterprise BuildTools) do if not defined VC for %%Y in (2022 2019) do if exist "%ProgramFiles%\Microsoft Visual Studio\%%Y\%%E\VC\Auxiliary\Build\vcvars64.bat" if not defined VC set "VC=%ProgramFiles%\Microsoft Visual Studio\%%Y\%%E\VC\Auxiliary\Build\vcvars64.bat"
if not defined VC if exist "%ProgramFiles(x86)%\Microsoft Visual Studio\2019\BuildTools\VC\Auxiliary\Build\vcvars64.bat" set "VC=%ProgramFiles(x86)%\Microsoft Visual Studio\2019\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
if not defined VC (echo build.cmd: no Visual Studio C++ tools found 1>&2 & exit /b 1)
call "%VC%" >nul || exit /b 1
set "WORK=%TEMP%\stile-native-%RANDOM%"
mkdir "%WORK%" || exit /b 1
copy /y "%~dp0launcher.c" "%WORK%\launcher.c" >nul
pushd "%WORK%"
cl /nologo /O1 /Os /GS- /Gs1000000 /Oi- /Zl /W3 /Brepro /Fo:launcher.obj /c launcher.c || (popd & exit /b 1)
link /nologo /Brepro /NODEFAULTLIB /SUBSYSTEM:CONSOLE /ENTRY:mainCRTStartup /MERGE:.rdata=.text /FILEALIGN:512 /OUT:stile-launcher.exe launcher.obj kernel32.lib || (popd & exit /b 1)
popd
copy /y "%WORK%\stile-launcher.exe" "%OUT%\stile-launcher.exe" >nul
rmdir /s /q "%WORK%"
for /f "skip=1 delims=" %%H in ('certutil -hashfile "%~dp0launcher.c" SHA256') do if not defined SUM set "SUM=%%H"
for /f "skip=1 delims=" %%H in ('certutil -hashfile "%OUT%\stile-launcher.exe" SHA256') do if not defined SUME set "SUME=%%H"
>"%~dp0launcher.sha256" echo source %SUM: =%
>>"%~dp0launcher.sha256" echo exe %SUME: =%
echo built "%OUT%\stile-launcher.exe"
