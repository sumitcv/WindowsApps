@echo off
setlocal
set "PYTHON_BIN=C:\msys64\ucrt64\bin\python.exe"
if exist "%PYTHON_BIN%" (
    "%PYTHON_BIN%" "%~dp0main.py"
) else (
    python "%~dp0main.py"
)
