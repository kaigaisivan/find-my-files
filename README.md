# Find My Files

Fast file search for Windows, using a local SQLite index. It comes with a simple window and a command line.

## Features

- Search by part of a file name, newest files first
- Filter by file type
- Search for words inside plain text, log and code files
- Open a file or show it in its folder
- Everything stays on your computer

## Run it

Needs Python 3.9 or newer. No extra packages.

```powershell
python fast_find_gui.pyw          # the window

python fast_find.py index         # command line: build the file list
python fast_find.py find report --ext pdf
python fast_find.py find --ext log --grep error
```

## Build a standalone .exe

```powershell
python -m pip install pyinstaller
python -m PyInstaller --onefile --windowed --name FindMyFiles --icon fast_find.ico --add-data "fast_find.ico;." fast_find_gui.pyw
```

The app is created in the `dist` folder.

## Tests

```powershell
python -m unittest -v
```

## Limits

- "Words inside" does not read Word, Excel or PDF files.
- The command line does not update the file list by itself. The window updates it each time it opens.
