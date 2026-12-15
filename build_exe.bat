@echo off
REM ==========================================================
REM  Gera Extrator4Laudo.exe (Windows) com PyInstaller, nesta pasta
REM  Requisito: Python 3.10+ instalado (marcar "Add to PATH")
REM  A internet so e usada aqui, para baixar PyInstaller, Pillow e PyMuPDF.
REM ==========================================================
cd /d "%~dp0"
if not exist .venv python -m venv .venv
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip pyinstaller pillow pymupdf
if not exist fundo_laudo.png python gerar_fundo.py
pyinstaller --noconfirm --onefile --windowed --name Extrator4Laudo --icon "%~dp0icone.ico" --add-data "%~dp0fundo_laudo.png;." --add-data "%~dp0icone.ico;." --workpath build --specpath build --distpath "%~dp0." extrator4laudo.py
rmdir /s /q build
echo.
echo Executavel gerado em: %~dp0Extrator4Laudo.exe
pause
