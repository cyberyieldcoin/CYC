/* Shim for mingw-w64 cross builds: Microsoft's WebView2.h includes
 * "EventToken.h" (Windows SDK spelling), while mingw ships the same
 * header as <eventtoken.h> and the Linux filesystem is case-sensitive.
 * On a real Windows SDK this file is unnecessary but harmless. */
#pragma once
#include <eventtoken.h>
