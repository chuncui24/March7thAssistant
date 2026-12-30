@echo off
setlocal
set "VENV_PYW=D:\Agent_All\Git\March7thAssistant\.venv\Scripts\pythonw.exe"
set "VENV_PY=D:\Agent_All\Git\March7thAssistant\.venv\Scripts\python.exe"
if exist "%VENV_PYW%" (
    start "" "%VENV_PYW%" "%~dp0main.py"
) else (
    "%VENV_PY%" "%~dp0main.py"
)
