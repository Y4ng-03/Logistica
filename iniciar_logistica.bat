@echo off
title Logistica y Distribucion - Planta Minalba (RP06)
cd /d "%~dp0"
echo Iniciando servidor en http://127.0.0.1:5050 ...
start "" http://127.0.0.1:5050
python app.py
pause
