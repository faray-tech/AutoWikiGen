@echo off
:: Sets the current directory as base path for use with portable envs
set BASE_DIR=%~dp0
set PYTHON_EXE=%BASE_DIR%python\python.exe

echo Starting Portable Python Environment...
%PYTHON_EXE% -c "import llama_cpp; print('llama.cpp successfully loaded!')"

:: Keeps the command window open so you can type further commands
cmd /k