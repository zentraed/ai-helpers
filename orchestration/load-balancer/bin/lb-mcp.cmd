@echo off
setlocal
for %%I in ("%~dp0..") do set "LB_DIR=%%~fI"
if defined PYTHONPATH (
    set "PYTHONPATH=%LB_DIR%;%PYTHONPATH%"
) else (
    set "PYTHONPATH=%LB_DIR%"
)
if not defined LB_PYTHON set "LB_PYTHON=python"
"%LB_PYTHON%" -m lb mcp
