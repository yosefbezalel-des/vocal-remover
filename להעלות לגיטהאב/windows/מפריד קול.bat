@echo off
chcp 65001 >nul
title מפריד קול
cd /d "%~dp0"

REM אם אין venv — התקנה אוטומטית
if not exist "venv\Scripts\python.exe" (
    echo.
    echo ============================================
    echo   מפריד קול - התקנה ראשונית
    echo ============================================
    echo.

    REM בדיקת Python
    where python >nul 2>nul
    if errorlevel 1 (
        echo [שגיאה] Python לא מותקן!
        echo.
        echo יש להוריד ולהתקין Python 3 מהאתר:
        echo https://www.python.org/downloads/
        echo.
        echo חשוב לסמן: "Add Python to PATH" בזמן ההתקנה.
        echo.
        pause
        exit /b 1
    )

    echo Python נמצא. מתקין את התוכנה...
    echo ההתקנה לוקחת כ-5-10 דקות בפעם הראשונה בלבד.
    echo אל תסגרו את החלון!
    echo.

    python -m venv venv
    if errorlevel 1 (
        echo [שגיאה] יצירת סביבת Python נכשלה.
        pause
        exit /b 1
    )

    call venv\Scripts\activate.bat

    echo מעדכן pip...
    python -m pip install --upgrade pip setuptools wheel -q

    echo מתקין ספריות...
    pip install "setuptools<81" -q
    pip install demucs soundfile imageio-ffmpeg pywebview "basic-pitch[onnx]" Pillow pretty_midi librosa -q

    if errorlevel 1 (
        echo.
        echo [שגיאה] ההתקנה נכשלה. בדקו את החיבור לאינטרנט.
        pause
        exit /b 1
    )

    echo.
    echo ============================================
    echo   ההתקנה הסתיימה בהצלחה!
    echo ============================================
    echo.
    timeout /t 2 >nul
)

REM הפעלת התוכנה
start "" "venv\Scripts\pythonw.exe" "app.py"
