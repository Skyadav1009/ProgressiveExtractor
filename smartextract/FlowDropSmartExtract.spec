import os
from pathlib import Path
from runpy import run_path

from PyInstaller.utils.hooks import copy_metadata
from PyInstaller.utils.win32.versioninfo import FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct, VSVersionInfo

root = Path(SPECPATH).resolve()
version = os.environ.get("SMARTEXTRACT_BUILD_VERSION") or run_path(str(root / "__init__.py"))["__version__"]
parts = (*map(int, version.split(".")), 0)
version_resource = VSVersionInfo(
    ffi=FixedFileInfo(filevers=parts, prodvers=parts, mask=0x3f, flags=0, OS=0x40004, fileType=1, subtype=0, date=(0, 0)),
    kids=[
        StringFileInfo([StringTable("040904B0", [
            StringStruct("FileDescription", "FlowDrop SmartExtract"),
            StringStruct("FileVersion", version),
            StringStruct("ProductName", "FlowDrop SmartExtract"),
            StringStruct("ProductVersion", version),
        ])]),
        VarFileInfo([VarStruct("Translation", [1033, 1200])]),
    ],
)
analysis = Analysis(
    [str(root / "launcher.py")],
    pathex=[str(root.parent)],
    binaries=[(str(root / "_unrar" / "UnRAR64.dll"), "smartextract/_unrar")],
    datas=[(str(root.parent / "LICENSE"), "licenses/FlowDrop"),
           (str(root / "_unrar" / "license.txt"), "licenses/UnRAR")]
    + copy_metadata("PySide6-Essentials") + copy_metadata("shiboken6"),
)
python_archive = PYZ(analysis.pure)
executable = EXE(python_archive, analysis.scripts, [], exclude_binaries=True,
                 name="FlowDropSmartExtract", console=False, upx=False, version=version_resource)
bundle = COLLECT(executable, analysis.binaries, analysis.datas, name="FlowDropSmartExtract", upx=False)
