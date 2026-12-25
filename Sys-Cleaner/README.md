# Sys-Cleaner

Python + Tkinter desktop UI to scan your Windows `C:\` drive (or any selected folder) and list unnecessary files **without deleting anything automatically**.

## Features
- **Scan-only by default**: Inspects `C:\` in a background thread with live progress and a Stop button.
- **Protected OS paths**: Automatically skips critical Windows system directories (`System32`, `WinSxS`, `Program Files`, etc.).
- **Categorized findings**:
  - **Temp & Cache**: `.tmp`, `.temp`, `.bak`, `.old`, `Thumbs.db`, and files inside `Temp` / `Cache` / `__pycache__` folders.
  - **Logs & Dumps**: `.log`, `.dmp`, `.mdmp`, `.wer`, `.etl`.
  - **Installers**: `.msi`, `.msp`, `.msu`, `.cab` in `Downloads` or `Temp`.
  - **Large Files**: Files above your configurable MB threshold (default `100 MB`).
- **Search, Filter & Sort**: Filter by keyword or category, sort by size/name/modified date, and double-click to open the file location in Explorer.
- **Safe Manual Cleanup (Optional)**: Nothing is pre-selected; you can manually check specific files and move them to the Windows Recycle Bin with confirmation.

## Run
Double-click `run.bat` or run:
```powershell
C:\msys64\ucrt64\bin\python.exe main.py
```
