@echo off
rem ===========================================================================
rem  UnifiedMedia dependency self-check (thin shell).
rem
rem  All logic lives in app/bootstrap/dependency_check.py so it can be unit
rem  tested; this file only locates the project venv and forwards arguments.
rem
rem  ASCII-only on purpose: cmd.exe decodes non-BOM UTF-8 scripts as the OEM
rem  code page, so Chinese literals here would turn into mojibake.
rem
rem  Usage:
rem      scripts\check_dependencies.cmd          report only  (exit 0 / 1)
rem      scripts\check_dependencies.cmd --fix    run pip for what is missing
rem ===========================================================================
setlocal
set "ROOT=%~dp0.."
set "PY=%ROOT%\.venv\Scripts\python.exe"

if not exist "%PY%" (
    echo [ERROR] Project venv not found:
    echo         %PY%
    echo.
    echo Create it first, then install requirements:
    echo     python -m venv .venv
    echo     .venv\Scripts\python.exe -m pip install -r requirements.txt
    exit /b 1
)

pushd "%ROOT%" >nul
"%PY%" -m app.bootstrap.dependency_check %*
set "CODE=%ERRORLEVEL%"
popd >nul

if not "%CODE%"=="0" exit /b 1
exit /b 0
