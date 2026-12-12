@echo off
cd /d "C:\Users\developer_automate\bot_downloads_dashboard_cp"

:: Fuerza UTF-8 para evitar errores de acentos/tablas Rich al guardar logs sin consola
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

:: Obtiene fecha actual YYYY-MM-DD independiente de la configuracion regional de Windows
for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set FECHA_LOG=%%i

if not exist "logs" mkdir "logs"

echo ============================================================================ >> "logs\scheduler_%FECHA_LOG%.log"
echo [%DATE% %TIME%] Iniciando auto-sync universal (7 dias atras hasta ayer)... >> "logs\scheduler_%FECHA_LOG%.log"

"C:\Users\developer_automate\bot_downloads_dashboard_cp\.venv\Scripts\python.exe" main.py auto-sync --bot todos --lookback-days 7 --headless true --notify >> "logs\scheduler_%FECHA_LOG%.log" 2>&1

set EXIT_CODE=%ERRORLEVEL%
echo [%DATE% %TIME%] Finalizado con codigo de salida: %EXIT_CODE% >> "logs\scheduler_%FECHA_LOG%.log"
exit /b %EXIT_CODE%