@echo off
rem Runs two PAPER test desks to compare: a local Ollama model (http://localhost:8041) and the simple rules (no page).
rem Close both windows to stop. Data: %USERPROFILE%\hedge-desk-local
cd /d "%~dp0"
set "DATA=%USERPROFILE%\hedge-desk-local"
if not exist "%DATA%" mkdir "%DATA%"
if not exist "%DATA%\portfolio.csv" copy portfolio.example.csv "%DATA%\portfolio.csv" >nul
if "%1"=="rules" goto rules
curl -s -m 5 -o nul http://localhost:8041/ && echo Already running. && exit /b
start "gtrade rules test" /min "%~f0" rules
title gtrade local model test
:model
python -m hedge_desk app --settings settings.local.txt --portfolio "%DATA%\portfolio.csv" --db "%DATA%\local.db" --port 8041
ping -n 31 127.0.0.1 >nul
goto model
:rules
python -m hedge_desk run --settings settings.small.txt --portfolio "%DATA%\portfolio.csv" --db "%DATA%\rules.db"
ping -n 31 127.0.0.1 >nul
goto rules
