# WebView2 SDK (vendored, Microsoft official)

Used only by the Windows shell `win-launcher.c` (CYC-Qt.exe native
window). The WebView2 *runtime* is NOT bundled: CYC-Qt uses the
system Evergreen runtime that ships with Windows 10/11 and Microsoft
Edge. Only the small loader DLL below ships in the Windows package,
next to `CYC-Qt.exe`.

## Provenance (audited 2026-12-24)

- Package: `Microsoft.Web.WebView2` version **1.0.4443.33**
  (latest stable at audit time), authors: Microsoft,
  project https://aka.ms/webview
- Source: official NuGet flat container
  `https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/1.0.4443.33/microsoft.web.webview2.1.0.4443.33.nupkg`
- nupkg size 9,863,386 bytes, SHA-256
  `a570cb0767db31c525040c4f889aa32cedbd71ff92d5fc2e0e98b85f9530d44b`
- Files taken from the nupkg, unmodified:
  - `build/native/include/WebView2.h` -> `WebView2.h`
    (2,981,562 bytes, SHA-256
    `730fa7bf0c90f0f3caebff4a2fd3827afa894c67bbc8fe06ffff0037183c9198`)
  - `build/native/x64/WebView2Loader.dll` -> `WebView2Loader.dll`
    (195,440 bytes, SHA-256
    `dd047a017443d2464760e48a135908e95a87d4b2a08e12e2b60ce54d94596044`)
  - `LICENSE.txt`, `NOTICE.txt` (Microsoft license/notices, kept as-is)
- `EventToken.h` in this folder is our own 3-line shim for mingw
  cross builds (see the file); it is not from Microsoft.

`build_windows_package.py` verifies the SHA-256 of `WebView2.h` and
`WebView2Loader.dll` against the values above before compiling /
packaging, and refuses to build on mismatch. To upgrade: download
the new nupkg from the same official NuGet source, re-audit, replace
the files and update the hashes here and in the build script.
