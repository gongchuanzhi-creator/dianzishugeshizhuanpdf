@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem ---- locate the main script (any .py except the parser module) ----
set "APP="
for %%F in ("%~dp0*.py") do (
  if /i not "%%~nxF"=="azw3_reader.py" if not defined APP set "APP=%%~fF"
)
if not defined APP (
  echo [ERROR] Main script not found next to this .bat file.
  pause
  exit /b 1
)

rem ---- pick a windowed Python interpreter ----
set "PYW="
if exist "%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe" set "PYW=%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe"
if not defined PYW if exist "C:\Python314\pythonw.exe" set "PYW=C:\Python314\pythonw.exe"
if not defined PYW if exist "%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe" set "PYW=%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
if not defined PYW if exist "%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe" set "PYW=%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe"
if not defined PYW for /f "delims=" %%P in ('where pythonw.exe 2^>nul') do if not defined PYW set "PYW=%%P"

if defined PYW (
  start "" "%PYW%" "%APP%" %*
  exit /b 0
)

rem ---- fallback: console python (shows errors) ----
set "PY="
for /f "delims=" %%P in ('where python.exe 2^>nul') do if not defined PY set "PY=%%P"
if not defined PY (
  echo [ERROR] Python 3 not found. Please install Python 3.9+ from python.org
  echo         and remember to tick "Add python.exe to PATH".
  pause
  exit /b 1
)
"%PY%" "%APP%" %*
if errorlevel 1 pause
