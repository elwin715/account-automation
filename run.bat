@echo off
TITLE Account Updater
REM Runs bot_launcher.py from this script's own folder, wherever the project is placed
set SCRIPT_PATH=%~dp0bot_launcher.py
python "%SCRIPT_PATH%"
TIMEOUT /T 60

