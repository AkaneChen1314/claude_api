@echo off
chcp 65001 >nul
cd /d "%~dp0"
title API大神 啟動中…
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set "PY="
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY (
  where py >nul 2>nul && set "PY=py -3"
)
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo.
  echo 找不到 Python。請先到 https://www.python.org/downloads/ 安裝 Python 3.10 以上版本，
  echo 安裝時記得勾選 Add python.exe to PATH，裝好後再點一次這個檔案。
  echo.
  pause
  exit /b 1
)
%PY% app\launcher.py --prepare
if errorlevel 1 (
  echo.
  echo 準備執行環境失敗，請確認網路連線後再試一次。
  pause
  exit /b 1
)
rem 主程式在工作列上「最小化」執行；關閉那個視窗就會結束程式
start "API大神（關閉這個視窗就會結束程式）" /min cmd /c "chcp 65001 >nul & .venv\Scripts\python.exe app\server.py || pause"
.venv\Scripts\python.exe app\launcher.py --wait
if errorlevel 1 (
  echo.
  echo 程式沒有順利啟動。請點工作列上最小化的「API大神」視窗，看看裡面的錯誤訊息。
  pause
)
