@echo off
setlocal
set "INVOICE_PY=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
if exist "%INVOICE_PY%" (
    "%INVOICE_PY%" -c "import pypdf, tkinter" >nul 2>&1
    if not errorlevel 1 (
        "%INVOICE_PY%" "%~dp0invoice.py" %*
        if errorlevel 1 pause
        exit /b
    )
)
py -3 -c "import pypdf, tkinter; assert int(pypdf.__version__.split('.')[0]) >= 5" >nul 2>&1
if errorlevel 1 (
    echo Install Python 3.9+ and run: py -3 -m pip install "pypdf>=5,<7"
    pause
    exit /b 1
)
py -3 "%~dp0invoice.py" %*
if errorlevel 1 pause
