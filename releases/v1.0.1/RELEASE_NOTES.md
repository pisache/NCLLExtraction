## NCLL Canada Tracker 1.0.1

This Windows x64 release reorganizes the source into the `ncll_tracker/` application package and `tools/` utilities. The desktop starts from source with `python -m ncll_tracker`. Existing `python main.py` commands and the `build.bat` entry point remain available.

To upgrade a portable installation, close the app and replace `NCLL_Tracker.exe` with the executable from the ZIP. Keep your existing `config` and `data` folders. For a fresh installation, extract the full ZIP to a writable folder and keep the included `config` folder beside the executable. The executable is unsigned and Windows may display a security warning.

The regression suite passed all 57 tests, including verification of the committed search grid against the saved national boundary inputs. The source app and Windows executable were tested offline on the development Windows workstation. Live ISED extraction and operation on a separate clean Windows machine remain unverified for this build.
