@echo off
title SnakeUSBIP Cloud - Firebase Deploy
color 0E
echo.
echo  ================================================
echo   SnakeUSBIP Cloud - Firebase Deploy Script
echo  ================================================
echo.

cd /d "C:\Users\LENVOVO\Desktop\Gps\mydoc scanner\New folder\usbip_dashboard"

echo [1/4] Checking Firebase CLI...
npx firebase-tools --version
if %errorlevel% neq 0 (
    echo Installing Firebase CLI...
    npm install -g firebase-tools
)

echo.
echo [2/4] Firebase Login (Browser mein login kariye)...
npx firebase-tools login
if %errorlevel% neq 0 (
    echo Login failed! Please try manually: firebase login
    pause
    exit /b 1
)

echo.
echo [3/4] Building Flutter Web App...
flutter build web --release --no-tree-shake-icons --no-wasm-dry-run
if %errorlevel% neq 0 (
    echo Build failed!
    pause
    exit /b 1
)

echo.
echo [4/4] Deploying to Firebase Hosting...
npx firebase-tools deploy --only hosting --project usbip-c0060

echo.
echo  ================================================
echo   Deploy Complete!
echo   App URL: https://usbip-c0060.web.app
echo  ================================================
echo.
pause
