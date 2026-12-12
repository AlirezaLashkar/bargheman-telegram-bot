@echo off
pushd "%~dp0"
where python >nul 2>nul
if %ERRORLEVEL% NEQ 0 (
    echo Python was not found in PATH. Please install Python 3.10+ and add it to PATH.
    popd
    pause
    exit /b 1
)
python main.py run %*
set EXIT_CODE=%ERRORLEVEL%
popd
echo.
pause
exit /b %EXIT_CODE%
