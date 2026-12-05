@echo off
cd /d "%~dp0"
title Reset API Key
echo ============================================
echo   AI Fault Diagnosis Assistant - Reset API Key
echo ============================================
echo.
echo Opening browser for API Key configuration.
echo After saving, the service starts automatically.
echo Keep this window open. Close it to stop the service.
echo.
AI-Diag.exe --setup
