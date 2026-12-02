@echo off
setlocal
cd /d "%~dp0"
echo Running the real TCP three-client demonstration.
python demo.py
pause
