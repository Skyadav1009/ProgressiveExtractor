# FlowDrop SmartExtract

Offline Windows x64 utility for inspecting and extracting ZIP and ZIP64 archives. Safe mode preserves the source. Progressive mode frees allocated space from verified entries on the same local NTFS volume after explicit confirmation.

## Download

1. Open the [latest release](https://github.com/Skyadav1009/ProgressiveExtractor/releases/latest) and download the Windows x64 ZIP under **Assets**.
2. Select **Extract All** and open `FlowDropSmartExtract.exe` from the extracted folder. Keep `_internal` alongside it.
3. Select your archive and an output folder, then choose **Inspect ZIP** to see the storage estimate and extraction order.

The [SmartExtract guide](docs/SMARTEXTRACT.md) covers recovery, disk planning, and local builds.

## Automatic Windows releases

The [release workflow](.github/workflows/windows-release.yml) runs on pushes to `main` that touch the desktop runtime, its dependencies, or its build recipe. It runs the ZIP and NTFS tests on a standard Windows runner, builds a portable ZIP, and publishes it to GitHub Releases. Website updates go through the separate [FlowDrop repository](https://github.com/Skyadav1009/FlowDrop).

The version uses the major and minor values from `smartextract/__init__.py` and the Actions run number as the patch. For example, the first run on the `0.1` line publishes `v0.1.1`. The executable metadata and ZIP filename carry the same version. Rerunning a successful release preserves the published asset. The release notes include a SHA-256 checksum.
