@echo off
cd /d "%~dp0"
set PYTHONPATH=src
echo Starting HR-to-Moodle Learner Importer in your browser...
python -m hr_moodle_import ui --open-browser
pause
