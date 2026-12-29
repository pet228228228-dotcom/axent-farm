@echo off
rem Manual start in a console window. Ctrl+C stops the loop.
rem For unattended autostart run install_task.ps1 once.
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
python axent_farm.py run
pause
