@echo off
chcp 65001 >nul
setlocal
set PY=D:\QuantDinger\.venv\Scripts\python.exe
set SCRIPT=D:\QuantDinger\scripts\claude_desktop_gateway.py
set LOG=D:\QuantDinger\tmp\claude_desktop_gateway.log
if not exist "%PY%" set PY=python
echo Starting Claude Desktop gateway at http://127.0.0.1:15723 ...
start "ClaudeGateway" /min "%PY%" "%SCRIPT%" >> "%LOG%" 2>&1
timeout /t 2 /nobreak >nul
curl -s -m 5 http://127.0.0.1:15723/health
echo.
echo Gateway log: %LOG%
