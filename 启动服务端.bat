@echo off
setlocal
cd /d "%~dp0"
echo Starting TCP chat server at 127.0.0.1:8765
echo Press Ctrl+C to stop the server.
python src\server.py --host 127.0.0.1 --port 8765 --db chat.db
pause
