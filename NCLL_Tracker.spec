# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files

root = Path(SPECPATH)
analysis = Analysis([str(root / 'ncll_tracker' / '__main__.py')], pathex=[str(root)],
                    datas=[*collect_data_files('certifi'), (str(root / 'assets' / 'tracker.ico'), 'assets')],
                    excludes=['matplotlib', 'unittest'])
program = PYZ(analysis.pure)
exe = EXE(program, analysis.scripts, analysis.binaries, analysis.datas, [],
          name='NCLL_Tracker', console=False, upx=False, uac_admin=False,
          icon=str(root / 'assets' / 'tracker.ico'), version=str(root / 'windows-version.txt'))
