@echo off
TITLE Account Closing Workflow
REM Runs closing_workflow.py from this script's own folder, wherever the project is placed
set SCRIPT_PATH=%~dp0closing_workflow.py
python "%SCRIPT_PATH%"

