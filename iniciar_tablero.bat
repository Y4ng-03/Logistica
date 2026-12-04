@echo off
cd /d "%~dp0"
echo Iniciando Tablero de Logistica y Distribucion - Planta Minalba (RP06)...
start "" http://localhost:5050
python app.py
pause
