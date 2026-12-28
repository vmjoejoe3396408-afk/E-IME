@echo off
chcp 65001 >nul
setlocal
set "SCRIPT_DIR=%~dp0"
where pythonw >nul 2>&1
if %errorlevel%==0 (
    start "" pythonw "%SCRIPT_DIR%app.py"
) else (
    start "" python "%SCRIPT_DIR%app.py"
)
endlocal
