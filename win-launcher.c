/* CYC-Qt Windows native shell (WebView2).
 *
 * Double-clicking CYC-Qt.exe opens a real native window (blue CY icon,
 * title follows the wallet page title "CYC Core - <wallet name>") with
 * the wallet UI inside a WebView2 control. No browser, no address bar,
 * and the internal loopback address is never shown to the user.
 *
 * Behaviour:
 * - Uses the system Microsoft Edge WebView2 Evergreen runtime (ships
 *   with Windows 10/11); only WebView2Loader.dll is bundled, next to
 *   this exe. If the runtime is missing we say so in a message box and
 *   offer Microsoft's download page -- we never fall back to opening
 *   the wallet in a browser.
 * - Closing the window always ends the node (graceful stop, then the
 *   job tree and the node process itself are terminated). A second
 *   double-click while the window is open just brings it to front.
 *   If a previous shell died leaving a windowless CYC-Qt.exe behind,
 *   or a stale node still holds the internal port, the new shell
 *   ends those leftovers itself and starts fresh -- the user never
 *   has to kill processes in a terminal (1.0.19, king 2026-12-26:
 *   close then reopen did nothing until processes were killed).
 * - Otherwise the bundled node (python\pythonw.exe lib\cyc\cycd.py) is
 *   started inside a Job Object (kill-on-close). Closing the window
 *   asks the node to stop gracefully (same "stop" as the console,
 *   which saves data and stops mining), waits briefly, and only then
 *   terminates the whole process tree via the job, so no node or
 *   mining worker is left behind.
 * - Wallet backup downloads go through the WebView2 DownloadStarting
 *   event and a normal Windows save dialog (default wallet.dat).
 * - JS alert/confirm/prompt use WebView2's default script dialogs.
 *   DevTools and the default right-click menu are disabled, like
 *   Bitcoin Core's Qt window; the status bar is disabled so hovering
 *   a link never reveals the internal address.
 * - If the internal port is held by a stale CYC node (healthy page
 *   or not), it is asked to stop, then terminated if needed, and a
 *   fresh owned node is started, so every window owns its node and
 *   closing it leaves nothing behind. Only if that node cannot be
 *   ended but serves a healthy page is it reused as a fallback. If
 *   the port is held by something else, the user gets a
 *   plain-language error with no address/port in it.
 *
 * Extra command-line arguments are passed through to cycd.py (for
 * example -datadir), except -open-browser, which is dropped: this
 * shell is the window now. -rpcport <n> is honoured for the window.
 *
 * Diagnostics: set CYC_QT_DEBUG_LOG=<path> to append shell log lines;
 * the node's stdout/stderr then go to cyc-node.log next to that file
 * (pythonw otherwise swallows tracebacks) and the node exit code is
 * logged, so a node that dies at startup says why.
 */
#define WIN32_LEAN_AND_MEAN
#define COBJMACROS
#include <windows.h>
#include <winsock2.h>
#include <ws2tcpip.h>
#include <iphlpapi.h>
#include <shellapi.h>
#include <commdlg.h>
#include <tlhelp32.h>
#include <objbase.h>
#include <stdio.h>
#include <stdarg.h>
#include <string.h>
#include <stdlib.h>
#include <ctype.h>
#include <wchar.h>

#include "WebView2.h"

#define DEFAULT_RPC_PORT 28332
#define WINDOW_CLASS L"CYCQtMainWindow"
#define TIMER_POLL 1
#define NODE_START_TIMEOUT_MS 90000

static char g_dir[MAX_PATH];          /* package folder (ANSI, for paths) */
static wchar_t g_dir_w[MAX_PATH];
static int g_port = DEFAULT_RPC_PORT;
static char g_datadir[MAX_PATH] = ""; /* -datadir override, for .ui-token */
static HWND g_hwnd = NULL;
static ICoreWebView2Controller *g_controller = NULL;
static ICoreWebView2 *g_webview = NULL;
static HANDLE g_node_proc = NULL;     /* node we started, if any */
static HANDLE g_job = NULL;
static int g_owns_node = 0;
static int g_node_ready = 0;          /* healthy UI seen on the port */
static int g_navigated = 0;
static int g_closing = 0;
static int g_dead_checks = 0;
static DWORD g_start_tick = 0;

/* WebView2Loader.dll entry points (loaded dynamically so a missing
 * loader/runtime produces a friendly message instead of a loader
 * error dialog from Windows). */
typedef HRESULT (STDAPICALLTYPE *PFN_CreateEnvWithOptions)(
    PCWSTR browserExecutableFolder, PCWSTR userDataFolder,
    ICoreWebView2EnvironmentOptions *environmentOptions,
    ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler *handler);
typedef HRESULT (STDAPICALLTYPE *PFN_GetBrowserVersion)(
    PCWSTR browserExecutableFolder, LPWSTR *versionInfo);
static PFN_CreateEnvWithOptions p_CreateEnvWithOptions = NULL;
static PFN_GetBrowserVersion p_GetBrowserVersion = NULL;

/* ------------------------------------------------------------------ */
/* small helpers                                                       */
/* ------------------------------------------------------------------ */

static void debug_log(const char *fmt, ...) {
    char path[MAX_PATH];
    if (!GetEnvironmentVariableA("CYC_QT_DEBUG_LOG", path, sizeof(path)) ||
        !path[0])
        return;
    FILE *f = fopen(path, "a");
    if (!f) return;
    va_list ap;
    va_start(ap, fmt);
    vfprintf(f, fmt, ap);
    va_end(ap);
    fputc('\n', f);
    fclose(f);
}

static void msgbox(const char *text) {
    MessageBoxA(g_hwnd, text, "CYC Core", MB_OK | MB_ICONINFORMATION);
}

static int read_ui_token(char *out, size_t out_size);
static int file_exists_a(const char *path) {
    return GetFileAttributesA(path) != INVALID_FILE_ATTRIBUTES;
}

/* ------------------------------------------------------------------ */
/* loopback node probing (internal only; never shown to the user)      */
/* ------------------------------------------------------------------ */

static SOCKET connect_loopback(int timeout_ms) {
    SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (s == INVALID_SOCKET) return INVALID_SOCKET;
    DWORD timeout = (DWORD)timeout_ms;
    setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, (const char *)&timeout,
               sizeof(timeout));
    setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, (const char *)&timeout,
               sizeof(timeout));
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons((u_short)g_port);
    addr.sin_addr.s_addr = htonl(0x7f000001);
    u_long nb = 1;
    ioctlsocket(s, FIONBIO, &nb);
    int rc = connect(s, (struct sockaddr *)&addr, sizeof(addr));
    if (rc == SOCKET_ERROR && WSAGetLastError() == WSAEWOULDBLOCK) {
        fd_set wf;
        FD_ZERO(&wf);
        FD_SET(s, &wf);
        struct timeval tv = {timeout_ms / 1000,
                             (timeout_ms % 1000) * 1000};
        rc = (select(0, NULL, &wf, NULL, &tv) > 0) ? 0 : SOCKET_ERROR;
        if (rc == 0) {
            int err = 0;
            int len = sizeof(err);
            if (getsockopt(s, SOL_SOCKET, SO_ERROR, (char *)&err, &len) != 0 ||
                err != 0)
                rc = SOCKET_ERROR;
        }
    }
    if (rc != 0) {
        closesocket(s);
        return INVALID_SOCKET;
    }
    nb = 0;
    ioctlsocket(s, FIONBIO, &nb);
    return s;
}

static int port_connectable(void) {
    SOCKET s = connect_loopback(700);
    if (s == INVALID_SOCKET) return 0;
    closesocket(s);
    return 1;
}

/* 1 if the page on the internal port is the real wallet UI. */
static int ui_healthy(void) {
    SOCKET s = connect_loopback(900);
    if (s == INVALID_SOCKET) return 0;
    const char *req = "GET / HTTP/1.0\r\nHost: localhost\r\n\r\n";
    send(s, req, (int)strlen(req), 0);
    static char buf[262144];
    int total = 0, n;
    while (total < (int)sizeof(buf) - 1 &&
           (n = recv(s, buf + total, (int)sizeof(buf) - 1 - total, 0)) > 0) {
        total += n;
        buf[total] = '\0';
        if (strstr(buf, "Balances")) break;
    }
    closesocket(s);
    buf[total] = '\0';
    return strstr(buf, "Balances") != NULL;
}

static DWORD listening_pid(void) {
    DWORD size = 0;
    GetExtendedTcpTable(NULL, &size, FALSE, AF_INET,
                        TCP_TABLE_OWNER_PID_LISTENER, 0);
    if (!size) return 0;
    MIB_TCPTABLE_OWNER_PID *table =
        (MIB_TCPTABLE_OWNER_PID *)malloc(size);
    if (!table) return 0;
    DWORD pid = 0;
    if (GetExtendedTcpTable(table, &size, FALSE, AF_INET,
                            TCP_TABLE_OWNER_PID_LISTENER, 0) == NO_ERROR) {
        for (DWORD i = 0; i < table->dwNumEntries; i++) {
            if (ntohs((u_short)table->table[i].dwLocalPort) == g_port) {
                pid = table->table[i].dwOwningPid;
                break;
            }
        }
    }
    free(table);
    return pid;
}

/* Only our own node (bundled pythonw) or a CYC binary counts as stale;
 * an unrelated program holding the port is reported, never killed. */
static int pid_looks_like_cyc(DWORD pid) {
    HANDLE h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (!h) return 0;
    char path[MAX_PATH];
    DWORD len = MAX_PATH;
    int ok = QueryFullProcessImageNameA(h, 0, path, &len);
    CloseHandle(h);
    if (!ok) return 0;
    char lower[MAX_PATH];
    size_t i;
    for (i = 0; path[i] && i < MAX_PATH - 1; i++)
        lower[i] = (char)tolower((unsigned char)path[i]);
    lower[i] = '\0';
    return strstr(lower, "pythonw") != NULL ||
           strstr(lower, "cyc-qt") != NULL ||
           strstr(lower, "\\cyc\\") != NULL;
}

/* Ask the node to stop the same way the wallet console "stop" does:
 * it stops mining, saves all data, then exits. */
static void request_node_stop(void) {
    SOCKET s = connect_loopback(1500);
    if (s == INVALID_SOCKET) return;
    const char *body = "{\"method\":\"stop\",\"params\":[]}";
    char token[256] = "";
    read_ui_token(token, sizeof(token));
    char req[1024];
    int len = snprintf(req, sizeof(req),
                       "POST /api/console HTTP/1.0\r\n"
                       "Host: localhost\r\n"
                       "Content-Type: application/json\r\n"
                       "X-CYC-Token: %s\r\n"
                       "Content-Length: %d\r\n\r\n%s",
                       token, (int)strlen(body), body);
    send(s, req, len, 0);
    char buf[1024];
    recv(s, buf, sizeof(buf), 0); /* best effort; node exits right after */
    closesocket(s);
}

/* ------------------------------------------------------------------ */
/* minimal COM objects (event handlers + environment options)          */
/* ------------------------------------------------------------------ */

/* One generic handler object: every WebView2 event handler interface
 * is IUnknown + Invoke(sender, args), so a single vtable shape with a
 * per-instance Invoke pointer and IID covers all of them. */
typedef struct Handler Handler;
struct Handler {
    void *lpVtbl;
    LONG ref;
    const IID *iid;
    HRESULT (STDMETHODCALLTYPE *invoke)(Handler *self, void *sender,
                                        void *args);
};

static HRESULT STDMETHODCALLTYPE handler_qi(Handler *self, REFIID riid,
                                            void **ppv) {
    if (!ppv) return E_POINTER;
    if (IsEqualIID(riid, &IID_IUnknown) || IsEqualIID(riid, self->iid)) {
        *ppv = self;
        InterlockedIncrement(&self->ref);
        return S_OK;
    }
    *ppv = NULL;
    return E_NOINTERFACE;
}
static ULONG STDMETHODCALLTYPE handler_addref(Handler *self) {
    return (ULONG)InterlockedIncrement(&self->ref);
}
static ULONG STDMETHODCALLTYPE handler_release(Handler *self) {
    LONG ref = InterlockedDecrement(&self->ref);
    if (ref == 0) free(self);
    return (ULONG)ref;
}
static HRESULT STDMETHODCALLTYPE handler_invoke(Handler *self, void *sender,
                                                void *args) {
    return self->invoke(self, sender, args);
}

typedef struct HandlerVtbl {
    HRESULT (STDMETHODCALLTYPE *QueryInterface)(Handler *, REFIID, void **);
    ULONG (STDMETHODCALLTYPE *AddRef)(Handler *);
    ULONG (STDMETHODCALLTYPE *Release)(Handler *);
    HRESULT (STDMETHODCALLTYPE *Invoke)(Handler *, void *, void *);
} HandlerVtbl;
static HandlerVtbl g_handler_vtbl = {handler_qi, handler_addref,
                                     handler_release, handler_invoke};

static Handler *make_handler(
    const IID *iid,
    HRESULT (STDMETHODCALLTYPE *invoke)(Handler *, void *, void *)) {
    Handler *h = (Handler *)calloc(1, sizeof(Handler));
    if (!h) return NULL;
    h->lpVtbl = &g_handler_vtbl;
    h->ref = 1;
    h->iid = iid;
    h->invoke = invoke;
    return h;
}

/* ------------------------------------------------------------------ */
/* WebView2 event handlers                                             */
/* ------------------------------------------------------------------ */

static int uri_is_internal(const wchar_t *uri) {
    wchar_t prefix[64];
    swprintf(prefix, 64, L"http://127.0.0.1:%d/", g_port);
    return uri && wcsncmp(uri, prefix, wcslen(prefix)) == 0;
}

static HRESULT STDMETHODCALLTYPE on_title_changed(Handler *self, void *sender,
                                                  void *args) {
    (void)self; (void)args;
    ICoreWebView2 *wv = (ICoreWebView2 *)sender;
    LPWSTR title = NULL;
    if (SUCCEEDED(ICoreWebView2_get_DocumentTitle(wv, &title)) && title &&
        title[0]) {
        SetWindowTextW(g_hwnd, title); /* "CYC Core - <wallet name>" */
        debug_log("title changed");
    }
    if (title) CoTaskMemFree(title);
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE on_navigation_starting(Handler *self,
                                                        void *sender,
                                                        void *args) {
    (void)self; (void)sender;
    ICoreWebView2NavigationStartingEventArgs *a =
        (ICoreWebView2NavigationStartingEventArgs *)args;
    LPWSTR uri = NULL;
    if (SUCCEEDED(ICoreWebView2NavigationStartingEventArgs_get_Uri(a, &uri)) &&
        uri) {
        if (!uri_is_internal(uri) && wcscmp(uri, L"about:blank") != 0) {
            /* External links go to the user's browser; the wallet
             * window itself never navigates away (no address bar to
             * come back with). Downloads such as the wallet backup
             * are internal and pass through to DownloadStarting. */
            ICoreWebView2NavigationStartingEventArgs_put_Cancel(a, TRUE);
            ShellExecuteW(NULL, L"open", uri, NULL, NULL, SW_SHOWNORMAL);
        }
    }
    if (uri) CoTaskMemFree(uri);
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE on_new_window(Handler *self, void *sender,
                                               void *args) {
    (void)self;
    ICoreWebView2NewWindowRequestedEventArgs *a =
        (ICoreWebView2NewWindowRequestedEventArgs *)args;
    ICoreWebView2NewWindowRequestedEventArgs_put_Handled(a, TRUE);
    LPWSTR uri = NULL;
    if (SUCCEEDED(ICoreWebView2NewWindowRequestedEventArgs_get_Uri(a, &uri)) &&
        uri) {
        if (uri_is_internal(uri))
            ICoreWebView2_Navigate((ICoreWebView2 *)sender, uri);
        else
            ShellExecuteW(NULL, L"open", uri, NULL, NULL, SW_SHOWNORMAL);
    }
    if (uri) CoTaskMemFree(uri);
    return S_OK;
}

/* Wallet backup (and any other download): normal Windows save dialog,
 * defaulting to the file name the node suggested (wallet.dat). */
static HRESULT STDMETHODCALLTYPE on_download_starting(Handler *self,
                                                      void *sender,
                                                      void *args) {
    (void)self; (void)sender;
    ICoreWebView2DownloadStartingEventArgs *a =
        (ICoreWebView2DownloadStartingEventArgs *)args;
    ICoreWebView2DownloadOperation *op = NULL;
    if (FAILED(ICoreWebView2DownloadStartingEventArgs_get_DownloadOperation(
            a, &op)) ||
        !op)
        return S_OK; /* let WebView2 use its default download handling */
    LPWSTR default_path = NULL;
    ICoreWebView2DownloadOperation_get_ResultFilePath(op, &default_path);
    wchar_t file[MAX_PATH] = L"wallet.dat";
    if (default_path && default_path[0]) {
        const wchar_t *base = wcsrchr(default_path, L'\\');
        wcsncpy(file, base ? base + 1 : default_path, MAX_PATH - 1);
    }
    OPENFILENAMEW ofn;
    memset(&ofn, 0, sizeof(ofn));
    ofn.lStructSize = sizeof(ofn);
    ofn.hwndOwner = g_hwnd;
    ofn.lpstrFilter = L"Wallet backup (*.dat)\0*.dat\0All files (*.*)\0*.*\0";
    ofn.lpstrFile = file;
    ofn.nMaxFile = MAX_PATH;
    ofn.lpstrDefExt = L"dat";
    ofn.lpstrTitle = L"Backup Wallet";
    ofn.Flags = OFN_OVERWRITEPROMPT | OFN_PATHMUSTEXIST | OFN_NOCHANGEDIR |
                OFN_HIDEREADONLY;
    if (GetSaveFileNameW(&ofn)) {
        ICoreWebView2DownloadStartingEventArgs_put_ResultFilePath(a, file);
        debug_log("download saved via dialog");
    } else {
        ICoreWebView2DownloadStartingEventArgs_put_Cancel(a, TRUE);
        debug_log("download cancelled in dialog");
    }
    /* Handled either way: no WebView2 download shelf/UI. */
    ICoreWebView2DownloadStartingEventArgs_put_Handled(a, TRUE);
    if (default_path) CoTaskMemFree(default_path);
    ICoreWebView2DownloadOperation_Release(op);
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE on_process_failed(Handler *self, void *sender,
                                                   void *args) {
    (void)self; (void)sender;
    ICoreWebView2ProcessFailedEventArgs *a =
        (ICoreWebView2ProcessFailedEventArgs *)args;
    COREWEBVIEW2_PROCESS_FAILED_KIND kind;
    if (SUCCEEDED(ICoreWebView2ProcessFailedEventArgs_get_ProcessFailedKind(
            a, &kind)) &&
        kind == COREWEBVIEW2_PROCESS_FAILED_KIND_BROWSER_PROCESS_EXITED &&
        !g_closing) {
        debug_log("webview browser process exited");
        msgbox("The wallet window had to close because its display "
               "component stopped.\n\nYour wallet and chain data are "
               "safe. Open CYC-Qt again to continue.");
        PostMessageW(g_hwnd, WM_CLOSE, 0, 0);
    }
    return S_OK;
}

static void resize_webview(void) {
    if (!g_controller || !g_hwnd) return;
    RECT rc;
    GetClientRect(g_hwnd, &rc);
    ICoreWebView2Controller_put_Bounds(g_controller, rc);
}


/* UI token: node writes <datadir>\.ui-token at startup; sensitive
 * /api calls (mining, send, console, backup) require it via the
 * CYC_UI_TOKEN cookie, exactly like the Mac/Linux shells inject.
 * The Windows shell never injected it, so every sensitive button
 * was rejected on real Windows (king 2026-12-26, Start Mining). */
static int read_ui_token(char *out, size_t out_size) {
    char path[MAX_PATH];
    if (g_datadir[0]) {
        snprintf(path, sizeof(path), "%s\\.ui-token", g_datadir);
    } else {
        char appdata[MAX_PATH] = "";
        if (!GetEnvironmentVariableA("APPDATA", appdata, sizeof(appdata)) ||
            !appdata[0])
            return 0;
        snprintf(path, sizeof(path), "%s\\CYC\\.ui-token", appdata);
    }
    FILE *f = fopen(path, "rb");
    if (!f) return 0;
    size_t n = fread(out, 1, out_size - 1, f);
    fclose(f);
    out[n] = '\0';
    while (n && (out[n-1] == '\n' || out[n-1] == '\r' ||
                 out[n-1] == ' ' || out[n-1] == '\t'))
        out[--n] = '\0';
    return n > 0;
}

static void inject_ui_token_cookie(void) {
    char token[256];
    if (!read_ui_token(token, sizeof(token))) {
        debug_log("ui token file not readable; sensitive actions will fail");
        return;
    }
    wchar_t wtoken[256];
    MultiByteToWideChar(CP_UTF8, 0, token, -1, wtoken, 256);
    ICoreWebView2_2 *wv2 = NULL;
    if (FAILED(ICoreWebView2_QueryInterface(g_webview, &IID_ICoreWebView2_2,
                                            (void **)&wv2)) || !wv2) {
        debug_log("ICoreWebView2_2 unavailable; cannot inject ui token");
        return;
    }
    ICoreWebView2CookieManager *cm = NULL;
    if (SUCCEEDED(ICoreWebView2_2_get_CookieManager(wv2, &cm)) && cm) {
        ICoreWebView2Cookie *cookie = NULL;
        if (SUCCEEDED(ICoreWebView2CookieManager_CreateCookie(
                cm, L"CYC_UI_TOKEN", wtoken, L"127.0.0.1", L"/",
                &cookie)) && cookie) {
            ICoreWebView2Cookie_put_IsHttpOnly(cookie, TRUE);
            HRESULT hr = ICoreWebView2CookieManager_AddOrUpdateCookie(cm, cookie);
            debug_log("ui token cookie injected hr=0x%08lx", hr);
            ICoreWebView2Cookie_Release(cookie);
        }
        ICoreWebView2CookieManager_Release(cm);
    }
    ICoreWebView2_2_Release(wv2);
}

static void navigate_if_ready(void) {
    if (g_navigated || !g_webview || !g_node_ready) return;
    inject_ui_token_cookie(); /* before first navigation, like Mac/Linux */
    wchar_t url[96];
    swprintf(url, 96, L"http://127.0.0.1:%d/", g_port);
    if (SUCCEEDED(ICoreWebView2_Navigate(g_webview, url))) {
        g_navigated = 1;
        debug_log("navigated to wallet UI");
    }
}

static void setup_webview(ICoreWebView2 *wv) {
    ICoreWebView2Settings *settings = NULL;
    if (SUCCEEDED(ICoreWebView2_get_Settings(wv, &settings)) && settings) {
        /* alert/confirm/prompt keep WebView2's default script dialogs
         * (the wallet uses all three, e.g. send confirmation and the
         * private-key prompt). */
        ICoreWebView2Settings_put_AreDefaultScriptDialogsEnabled(settings,
                                                                 TRUE);
        ICoreWebView2Settings_put_IsScriptEnabled(settings, TRUE);
        /* Native-window behaviour, like Bitcoin Core's Qt GUI. */
        ICoreWebView2Settings_put_AreDevToolsEnabled(settings, FALSE);
        ICoreWebView2Settings_put_AreDefaultContextMenusEnabled(settings,
                                                                 FALSE);
        /* Status bar would reveal the internal address on link hover. */
        ICoreWebView2Settings_put_IsStatusBarEnabled(settings, FALSE);
        /* Built-in error pages show the failing address; our own
         * polling reports node problems in plain language instead. */
        ICoreWebView2Settings_put_IsBuiltInErrorPageEnabled(settings, FALSE);
        ICoreWebView2Settings_put_IsWebMessageEnabled(settings, FALSE);
        ICoreWebView2Settings_put_AreHostObjectsAllowed(settings, FALSE);
        ICoreWebView2Settings_Release(settings);
    }
    EventRegistrationToken token;
    Handler *h;
    h = make_handler(&IID_ICoreWebView2DocumentTitleChangedEventHandler,
                     on_title_changed);
    if (h) {
        ICoreWebView2_add_DocumentTitleChanged(
            wv, (ICoreWebView2DocumentTitleChangedEventHandler *)h, &token);
        handler_release(h);
    }
    h = make_handler(&IID_ICoreWebView2NavigationStartingEventHandler,
                     on_navigation_starting);
    if (h) {
        ICoreWebView2_add_NavigationStarting(
            wv, (ICoreWebView2NavigationStartingEventHandler *)h, &token);
        handler_release(h);
    }
    h = make_handler(&IID_ICoreWebView2NewWindowRequestedEventHandler,
                     on_new_window);
    if (h) {
        ICoreWebView2_add_NewWindowRequested(
            wv, (ICoreWebView2NewWindowRequestedEventHandler *)h, &token);
        handler_release(h);
    }
    h = make_handler(&IID_ICoreWebView2ProcessFailedEventHandler,
                     on_process_failed);
    if (h) {
        ICoreWebView2_add_ProcessFailed(
            wv, (ICoreWebView2ProcessFailedEventHandler *)h, &token);
        handler_release(h);
    }
    /* Downloads (wallet backup) need ICoreWebView2_4; every current
     * Evergreen runtime has it. If an ancient runtime lacks it, the
     * backup still downloads to the default Downloads folder. */
    ICoreWebView2_4 *wv4 = NULL;
    if (SUCCEEDED(ICoreWebView2_QueryInterface(wv, &IID_ICoreWebView2_4,
                                               (void **)&wv4)) &&
        wv4) {
        h = make_handler(&IID_ICoreWebView2DownloadStartingEventHandler,
                         on_download_starting);
        if (h) {
            ICoreWebView2_4_add_DownloadStarting(
                wv4, (ICoreWebView2DownloadStartingEventHandler *)h, &token);
            handler_release(h);
        }
        ICoreWebView2_4_Release(wv4);
    } else {
        debug_log("ICoreWebView2_4 unavailable; default download handling");
    }
}

/* Completed handlers have Invoke(HRESULT result, IInterface *obj):
 * through the generic handler shape, "sender" carries the HRESULT and
 * "args" carries the interface pointer. */
static HRESULT STDMETHODCALLTYPE on_controller_created(Handler *self,
                                                       void *sender,
                                                       void *args) {
    (void)self;
    HRESULT result = (HRESULT)(INT_PTR)sender;
    ICoreWebView2Controller *controller = (ICoreWebView2Controller *)args;
    if (FAILED(result) || !controller) {
        debug_log("controller creation failed hr=0x%08lx", result);
        if (!g_closing) {
            msgbox("CYC Core could not open its wallet window.\n\n"
                   "Please make sure Microsoft Edge WebView2 Runtime is "
                   "installed and up to date, then open CYC-Qt again. "
                   "Your wallet and chain data are safe.");
            PostMessageW(g_hwnd, WM_CLOSE, 0, 0);
        }
        return S_OK;
    }
    g_controller = controller;
    ICoreWebView2Controller_AddRef(g_controller);
    ICoreWebView2 *wv = NULL;
    if (SUCCEEDED(ICoreWebView2Controller_get_CoreWebView2(g_controller,
                                                           &wv)) &&
        wv) {
        g_webview = wv; /* keep the reference from get_CoreWebView2 */
        setup_webview(g_webview);
    }
    /* Match the wallet page background (#f0f0f0) so there is no white
     * flash while the node starts. */
    ICoreWebView2Controller2 *c2 = NULL;
    if (SUCCEEDED(ICoreWebView2Controller_QueryInterface(
            g_controller, &IID_ICoreWebView2Controller2, (void **)&c2)) &&
        c2) {
        COREWEBVIEW2_COLOR bg = {255, 240, 240, 240};
        ICoreWebView2Controller2_put_DefaultBackgroundColor(c2, bg);
        ICoreWebView2Controller2_Release(c2);
    }
    ICoreWebView2Controller_put_IsVisible(g_controller, TRUE);
    resize_webview();
    debug_log("webview controller ready");
    navigate_if_ready();
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE on_environment_created(Handler *self,
                                                        void *sender,
                                                        void *args) {
    (void)self;
    HRESULT result = (HRESULT)(INT_PTR)sender;
    ICoreWebView2Environment *env = (ICoreWebView2Environment *)args;
    if (FAILED(result) || !env) {
        debug_log("environment creation failed hr=0x%08lx", result);
        if (!g_closing) {
            msgbox("CYC Core could not open its wallet window.\n\n"
                   "Please make sure Microsoft Edge WebView2 Runtime is "
                   "installed and up to date, then open CYC-Qt again. "
                   "Your wallet and chain data are safe.");
            PostMessageW(g_hwnd, WM_CLOSE, 0, 0);
        }
        return S_OK;
    }
    Handler *h = make_handler(
        &IID_ICoreWebView2CreateCoreWebView2ControllerCompletedHandler,
        on_controller_created);
    if (h) {
        ICoreWebView2Environment_CreateCoreWebView2Controller(
            env, g_hwnd,
            (ICoreWebView2CreateCoreWebView2ControllerCompletedHandler *)h);
        handler_release(h);
    }
    return S_OK;
}

/* User-data folder for WebView2: %APPDATA%\CYC\webview2, next to the
 * wallet data (never inside the package folder, which may be
 * read-only). start_webview creates the folders before use. */
static void webview_user_data_folder(wchar_t *out, size_t count) {
    wchar_t appdata[MAX_PATH] = L"";
    if (!GetEnvironmentVariableW(L"APPDATA", appdata, MAX_PATH) ||
        !appdata[0])
        wcsncpy(appdata, g_dir_w, MAX_PATH - 1);
    /* %ls, not %s: mingw ANSI stdio treats %s as a narrow string
     * even in swprintf, which would truncate wide paths. */
    swprintf(out, count, L"%ls\\CYC\\webview2", appdata);
}

static int start_webview(void) {
    wchar_t user_data[MAX_PATH];
    webview_user_data_folder(user_data, MAX_PATH);
    /* Create %APPDATA%\CYC and the webview2 folder ourselves first:
     * do not rely on the runtime creating the parent chain. */
    wchar_t parent[MAX_PATH];
    wcsncpy(parent, user_data, MAX_PATH - 1);
    parent[MAX_PATH - 1] = L'\0';
    wchar_t *slash = wcsrchr(parent, L'\\');
    if (slash) {
        *slash = L'\0';
        CreateDirectoryW(parent, NULL);
    }
    CreateDirectoryW(user_data, NULL);
    Handler *h = make_handler(
        &IID_ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler,
        on_environment_created);
    if (!h) return 0;
    /* NULL options = documented defaults. A hand-rolled
     * ICoreWebView2EnvironmentOptions returning empty strings (incl.
     * TargetCompatibleBrowserVersion) was rejected with
     * E_INVALIDARG (0x80070057) by runtime 149 on real Windows
     * (2026-12-26), so do not reintroduce it. */
    HRESULT hr = p_CreateEnvWithOptions(
        NULL, user_data, NULL,
        (ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler *)h);
    handler_release(h);
    debug_log("CreateCoreWebView2EnvironmentWithOptions hr=0x%08lx", hr);
    return SUCCEEDED(hr);
}

/* ------------------------------------------------------------------ */
/* node lifecycle                                                      */
/* ------------------------------------------------------------------ */

/* Graceful stop first (console "stop": saves data, stops mining),
 * then the job object guarantees the whole tree is gone. */
static void stop_owned_node(void) {
    if (!g_owns_node || !g_node_proc) return;
    if (WaitForSingleObject(g_node_proc, 0) != WAIT_OBJECT_0) {
        request_node_stop();
        DWORD deadline = GetTickCount() + 6000;
        while (WaitForSingleObject(g_node_proc, 100) != WAIT_OBJECT_0 &&
               (LONG)(deadline - GetTickCount()) > 0) {
            MSG msg;
            while (PeekMessageW(&msg, NULL, 0, 0, PM_REMOVE)) {
                /* Never dispatch close/destroy/quit re-entrantly while
                 * stopping: a second X click used to DestroyWindow
                 * inside this pump, WM_DESTROY posted WM_QUIT, this
                 * pump swallowed it, and the shell stayed alive
                 * windowless holding the single-instance mutex --
                 * reopening then silently did nothing (1.0.19). */
                if (msg.message == WM_CLOSE || msg.message == WM_DESTROY ||
                    msg.message == WM_QUIT)
                    continue;
                TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }
    }
    if (WaitForSingleObject(g_node_proc, 0) != WAIT_OBJECT_0) {
        debug_log("node did not stop gracefully; terminating job tree");
        if (g_job) TerminateJobObject(g_job, 0);
        /* Direct terminate too: if AssignProcessToJobObject failed
         * earlier the job holds nothing and the node would survive
         * the window (1.0.19). */
        TerminateProcess(g_node_proc, 0);
        WaitForSingleObject(g_node_proc, 3000);
    } else {
        debug_log("node stopped gracefully");
    }
}

static void poll_tick(void) {
    if (g_closing) return;
    if (g_owns_node && g_node_proc &&
        WaitForSingleObject(g_node_proc, 0) == WAIT_OBJECT_0) {
        DWORD exit_code = 0;
        GetExitCodeProcess(g_node_proc, &exit_code);
        debug_log("owned node exit code=%lu", exit_code);
        if (g_navigated) {
            /* Node stopped while the window was open (e.g. File ->
             * Exit in the wallet, or console "stop"): close quietly,
             * as the wallet page itself promises. */
            debug_log("owned node exited; closing window");
            PostMessageW(g_hwnd, WM_CLOSE, 0, 0);
        } else {
            debug_log("owned node exited before UI was ready");
            msgbox("The CYC node stopped before the wallet could open.\n\n"
                   "Details are in debug.log inside %APPDATA%\\CYC. "
                   "Your wallet and chain data are safe.");
            PostMessageW(g_hwnd, WM_CLOSE, 0, 0);
        }
        return;
    }
    if (!g_node_ready) {
        if (ui_healthy()) {
            g_node_ready = 1;
            debug_log("node UI healthy");
            navigate_if_ready();
        } else if (GetTickCount() - g_start_tick > NODE_START_TIMEOUT_MS) {
            debug_log("node start timed out");
            msgbox("The CYC node is taking too long to start.\n\n"
                   "Details are in debug.log inside %APPDATA%\\CYC. "
                   "Your wallet and chain data are safe.");
            PostMessageW(g_hwnd, WM_CLOSE, 0, 0);
        }
        return;
    }
    if (g_navigated && !g_owns_node) {
        /* Reused node stopped elsewhere (e.g. wallet Exit): follow it. */
        if (!port_connectable()) {
            if (++g_dead_checks >= 2) {
                debug_log("reused node went away; closing window");
                PostMessageW(g_hwnd, WM_CLOSE, 0, 0);
            }
        } else {
            g_dead_checks = 0;
        }
    }
}

static LRESULT CALLBACK wnd_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
    switch (msg) {
    case WM_SIZE:
        resize_webview();
        return 0;
    case WM_MOVE:
        if (g_controller)
            ICoreWebView2Controller_NotifyParentWindowPositionChanged(
                g_controller);
        return 0;
    case WM_SETFOCUS:
        if (g_controller)
            ICoreWebView2Controller_MoveFocus(
                g_controller, COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC);
        return 0;
    case WM_GETMINMAXINFO: {
        MINMAXINFO *mmi = (MINMAXINFO *)lp;
        mmi->ptMinTrackSize.x = 820;
        mmi->ptMinTrackSize.y = 560;
        return 0;
    }
    case WM_DPICHANGED: {
        RECT *rc = (RECT *)lp;
        SetWindowPos(hwnd, NULL, rc->left, rc->top, rc->right - rc->left,
                     rc->bottom - rc->top,
                     SWP_NOZORDER | SWP_NOACTIVATE);
        return 0;
    }
    case WM_TIMER:
        if (wp == TIMER_POLL) poll_tick();
        return 0;
    case WM_CLOSE:
        if (!g_closing) {
            g_closing = 1;
            KillTimer(hwnd, TIMER_POLL);
            stop_owned_node();
        }
        DestroyWindow(hwnd);
        return 0;
    case WM_DESTROY:
        if (g_controller) {
            ICoreWebView2Controller_Close(g_controller);
            ICoreWebView2Controller_Release(g_controller);
            g_controller = NULL;
        }
        if (g_webview) {
            ICoreWebView2_Release(g_webview);
            g_webview = NULL;
        }
        /* Closing the job handle is the final backstop: anything left
         * in the tree (node, mining workers) is terminated by Windows. */
        if (g_job) {
            CloseHandle(g_job);
            g_job = NULL;
        }
        if (g_node_proc) {
            CloseHandle(g_node_proc);
            g_node_proc = NULL;
        }
        PostQuitMessage(0);
        return 0;
    }
    return DefWindowProcW(hwnd, msg, wp, lp);
}

/* Start the bundled node inside a kill-on-close job. Returns 1 on
 * success. extra_args are already filtered (no -open-browser). */
static int start_node(const char *extra_args) {
    char pythonw[MAX_PATH], script[MAX_PATH];
    snprintf(pythonw, sizeof(pythonw), "%s\\python\\pythonw.exe", g_dir);
    snprintf(script, sizeof(script), "%s\\lib\\cyc\\cycd.py", g_dir);

    g_job = CreateJobObjectW(NULL, NULL);
    if (g_job) {
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION limits;
        memset(&limits, 0, sizeof(limits));
        limits.BasicLimitInformation.LimitFlags =
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        SetInformationJobObject(g_job, JobObjectExtendedLimitInformation,
                                &limits, sizeof(limits));
    }

    char cmd[4096];
    snprintf(cmd, sizeof(cmd), "\"%s\" \"%s\"%s%s", pythonw, script,
             extra_args[0] ? " " : "", extra_args);
    STARTUPINFOA si;
    PROCESS_INFORMATION pi;
    memset(&si, 0, sizeof(si));
    si.cb = sizeof(si);
    memset(&pi, 0, sizeof(pi));
    SetEnvironmentVariableA("PYTHONDONTWRITEBYTECODE", "1");
    SetEnvironmentVariableA("PYTHONUTF8", "1");
    SetEnvironmentVariableA("PYTHONIOENCODING", "utf-8");
    /* With CYC_QT_DEBUG_LOG set, capture the node's stdout/stderr to
     * cyc-node.log next to the debug log: pythonw has no console, so
     * an import-time traceback would otherwise vanish (exactly how
     * the missing-gzip startup death hid on 2026-12-26). */
    HANDLE node_log = INVALID_HANDLE_VALUE;
    char debug_path[MAX_PATH];
    if (GetEnvironmentVariableA("CYC_QT_DEBUG_LOG", debug_path,
                                sizeof(debug_path)) &&
        debug_path[0]) {
        char node_log_path[MAX_PATH];
        snprintf(node_log_path, sizeof(node_log_path), "%s", debug_path);
        char *slash = strrchr(node_log_path, '\\');
        if (slash)
            snprintf(slash + 1, sizeof(node_log_path) - (slash + 1 -
                     node_log_path), "cyc-node.log");
        else
            snprintf(node_log_path, sizeof(node_log_path), "cyc-node.log");
        SECURITY_ATTRIBUTES sa = {sizeof(sa), NULL, TRUE};
        node_log = CreateFileA(node_log_path, FILE_APPEND_DATA,
                               FILE_SHARE_READ | FILE_SHARE_WRITE, &sa,
                               OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
        if (node_log != INVALID_HANDLE_VALUE) {
            si.dwFlags |= STARTF_USESTDHANDLES;
            si.hStdOutput = node_log;
            si.hStdError = node_log;
            si.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
            SetEnvironmentVariableA("PYTHONUNBUFFERED", "1");
            debug_log("node stdout/stderr -> %s", node_log_path);
        } else {
            debug_log("could not open node log %s err=%lu", node_log_path,
                      GetLastError());
        }
    }
    BOOL created = CreateProcessA(pythonw, cmd, NULL, NULL,
                                  node_log != INVALID_HANDLE_VALUE,
                                  CREATE_NO_WINDOW | CREATE_SUSPENDED,
                                  NULL, g_dir, &si, &pi);
    if (node_log != INVALID_HANDLE_VALUE) CloseHandle(node_log);
    if (!created) {
        debug_log("CreateProcess node failed err=%lu", GetLastError());
        return 0;
    }
    if (g_job && !AssignProcessToJobObject(g_job, pi.hProcess))
        debug_log("AssignProcessToJobObject failed err=%lu (continuing)",
                  GetLastError());
    ResumeThread(pi.hThread);
    CloseHandle(pi.hThread);
    g_node_proc = pi.hProcess;
    g_owns_node = 1;
    debug_log("node started pid=%lu", pi.dwProcessId);
    return 1;
}

/* Copy cmdline dropping -open-browser/--open-browser (this shell is
 * the window; the node must not also open a browser), and honour
 * -rpcport <n> / -rpcport=<n> for the window's internal connection. */
static void filter_args(const char *cmdline, char *out, size_t out_size) {
    out[0] = '\0';
    if (!cmdline) return;
    const char *p = cmdline;
    size_t used = 0;
    while (*p) {
        while (*p == ' ' || *p == '\t') p++;
        if (!*p) break;
        const char *start = p;
        int in_quotes = 0;
        while (*p && (in_quotes || (*p != ' ' && *p != '\t'))) {
            if (*p == '"') in_quotes = !in_quotes;
            p++;
        }
        size_t len = (size_t)(p - start);
        char token[512];
        if (len >= sizeof(token)) len = sizeof(token) - 1;
        memcpy(token, start, len);
        token[len] = '\0';
        if (strcmp(token, "-open-browser") == 0 ||
            strcmp(token, "--open-browser") == 0)
            continue;
        if (strncmp(token, "-datadir=", 9) == 0)
            snprintf(g_datadir, sizeof(g_datadir), "%s", token + 9);
        else if (strncmp(token, "--datadir=", 10) == 0)
            snprintf(g_datadir, sizeof(g_datadir), "%s", token + 10);
        else if (strcmp(token, "-datadir") == 0 ||
                 strcmp(token, "--datadir") == 0) {
            const char *q = p;
            while (*q == ' ' || *q == '\t') q++;
            const char *e = q;
            while (*e && *e != ' ' && *e != '\t') e++;
            size_t dl = (size_t)(e - q);
            if (dl >= sizeof(g_datadir)) dl = sizeof(g_datadir) - 1;
            memcpy(g_datadir, q, dl);
            g_datadir[dl] = '\0';
        }
        if (strncmp(token, "-rpcport=", 9) == 0)
            g_port = atoi(token + 9);
        else if (strncmp(token, "--rpcport=", 10) == 0)
            g_port = atoi(token + 10);
        else if (strcmp(token, "-rpcport") == 0 ||
                 strcmp(token, "--rpcport") == 0) {
            /* value is the next token; peek without consuming here */
            const char *q = p;
            while (*q == ' ' || *q == '\t') q++;
            if (*q) g_port = atoi(q);
        }
        if (used + len + 2 < out_size) {
            if (used) out[used++] = ' ';
            memcpy(out + used, start, len);
            used += len;
            out[used] = '\0';
        }
    }
    if (g_port <= 0 || g_port > 65535) g_port = DEFAULT_RPC_PORT;
}

/* End windowless leftover CYC-Qt.exe shells from a previous run
 * (their window is gone but the process -- and the single-instance
 * mutex -- survived). Only our own exe name, never this process. */
static void kill_stale_shells(void) {
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (snap == INVALID_HANDLE_VALUE) return;
    PROCESSENTRY32W pe;
    pe.dwSize = sizeof(pe);
    DWORD self = GetCurrentProcessId();
    if (Process32FirstW(snap, &pe)) {
        do {
            if (pe.th32ProcessID == self) continue;
            if (_wcsicmp(pe.szExeFile, L"CYC-Qt.exe") != 0) continue;
            HANDLE h = OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE,
                                   FALSE, pe.th32ProcessID);
            if (h) {
                debug_log("ending stale windowless shell pid=%lu",
                          pe.th32ProcessID);
                TerminateProcess(h, 0);
                WaitForSingleObject(h, 3000);
                CloseHandle(h);
            }
        } while (Process32NextW(snap, &pe));
    }
    CloseHandle(snap);
}

/* ------------------------------------------------------------------ */
/* entry point                                                         */
/* ------------------------------------------------------------------ */

int WINAPI WinMain(HINSTANCE inst, HINSTANCE prev, LPSTR cmdline, int show) {
    (void)prev;
    char exe[MAX_PATH];
    if (!GetModuleFileNameA(NULL, exe, MAX_PATH)) return 1;
    snprintf(g_dir, sizeof(g_dir), "%s", exe);
    char *slash = strrchr(g_dir, '\\');
    if (slash) *slash = '\0';
    MultiByteToWideChar(CP_ACP, 0, g_dir, -1, g_dir_w, MAX_PATH);

    char extra_args[3072];
    filter_args(cmdline, extra_args, sizeof(extra_args));
    g_start_tick = GetTickCount();
    debug_log("CYC-Qt shell starting, internal port %d", g_port);

    /* Single window: a second double-click focuses the first. */
    HANDLE mutex = CreateMutexW(NULL, FALSE, L"Local\\CYC-Core-Qt-Window");
    if (mutex && GetLastError() == ERROR_ALREADY_EXISTS) {
        HWND existing = NULL;
        for (int i = 0; i < 10 && !existing; i++) {
            existing = FindWindowW(WINDOW_CLASS, NULL);
            if (!existing) Sleep(200);
        }
        if (existing) {
            if (IsIconic(existing)) ShowWindow(existing, SW_RESTORE);
            SetForegroundWindow(existing);
            debug_log("another CYC-Qt window is open; focusing it");
            return 0;
        }
        /* Mutex held but no window: a previous shell is stuck
         * windowless. End it and take over instead of silently
         * doing nothing on double-click (1.0.19). */
        debug_log("mutex held but no window; clearing stale shell");
        kill_stale_shells();
    }

    char pythonw[MAX_PATH], script[MAX_PATH], loader[MAX_PATH];
    snprintf(pythonw, sizeof(pythonw), "%s\\python\\pythonw.exe", g_dir);
    snprintf(script, sizeof(script), "%s\\lib\\cyc\\cycd.py", g_dir);
    snprintf(loader, sizeof(loader), "%s\\WebView2Loader.dll", g_dir);
    if (!file_exists_a(pythonw) || !file_exists_a(script) ||
        !file_exists_a(loader)) {
        msgbox("CYC Core files are incomplete.\n\n"
               "Please unzip the whole CYC-Core-1.0.25-win64 folder first, "
               "then double-click CYC-Qt.exe inside it. "
               "Do not run it from inside the zip file.");
        return 1;
    }

    /* Load the bundled WebView2 loader and check the system runtime
     * before starting anything: no runtime, no node, and absolutely
     * no silent fallback to a browser window. */
    wchar_t loader_w[MAX_PATH];
    swprintf(loader_w, MAX_PATH, L"%ls\\WebView2Loader.dll", g_dir_w);
    HMODULE loader_dll = LoadLibraryW(loader_w);
    debug_log("LoadLibrary loader %ls -> %p err=%lu", loader_w,
              (void *)loader_dll, GetLastError());
    if (loader_dll) {
        p_CreateEnvWithOptions = (PFN_CreateEnvWithOptions)GetProcAddress(
            loader_dll, "CreateCoreWebView2EnvironmentWithOptions");
        p_GetBrowserVersion = (PFN_GetBrowserVersion)GetProcAddress(
            loader_dll, "GetAvailableCoreWebView2BrowserVersionString");
    }
    if (!p_CreateEnvWithOptions || !p_GetBrowserVersion) {
        debug_log("WebView2Loader.dll could not be loaded");
        msgbox("CYC Core files are incomplete (its window component "
               "could not load).\n\nPlease unzip the whole "
               "CYC-Core-1.0.25-win64 folder again, then double-click "
               "CYC-Qt.exe inside it.");
        return 1;
    }
    LPWSTR runtime_version = NULL;
    HRESULT hr = p_GetBrowserVersion(NULL, &runtime_version);
    int have_runtime = SUCCEEDED(hr) && runtime_version && runtime_version[0];
    debug_log("WebView2 runtime check hr=0x%08lx version=%ls", hr,
              have_runtime ? runtime_version : L"(none)");
    if (runtime_version) CoTaskMemFree(runtime_version);
    if (!have_runtime) {
        int choice = MessageBoxA(
            NULL,
            "CYC Core needs the Microsoft Edge WebView2 Runtime to show "
            "its wallet window, and it was not found on this computer.\n\n"
            "It is a free Microsoft component that normally ships with "
            "Windows 10/11 and Microsoft Edge. Install the Evergreen "
            "runtime, then open CYC-Qt again.\n\n"
            "Open Microsoft's WebView2 download page now?\n\n"
            "Your wallet and chain data are safe; nothing was started.",
            "CYC Core", MB_YESNO | MB_ICONWARNING);
        if (choice == IDYES)
            ShellExecuteA(NULL, "open",
                          "https://developer.microsoft.com/microsoft-edge/"
                          "webview2/",
                          NULL, NULL, SW_SHOWNORMAL);
        return 1;
    }

    WSADATA wsa;
    WSAStartup(MAKEWORD(2, 2), &wsa);

    /* Clear any stale CYC node holding the internal port (healthy
     * or not) and start a fresh owned one, so closing this window
     * always ends the node and nothing is left to kill by hand.
     * A foreign program on the port is reported, never killed. */
    if (port_connectable()) {
        int healthy = ui_healthy();
        DWORD pid = listening_pid();
        if (pid && pid != GetCurrentProcessId() &&
            (healthy || pid_looks_like_cyc(pid))) {
            debug_log("ending stale CYC node pid=%lu healthy=%d", pid,
                      healthy);
            request_node_stop(); /* graceful: saves data first */
            for (int i = 0; i < 20 && port_connectable(); i++)
                Sleep(250);
            if (port_connectable()) {
                HANDLE h = OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE,
                                       FALSE, pid);
                if (h) {
                    TerminateProcess(h, 0);
                    WaitForSingleObject(h, 3000);
                    CloseHandle(h);
                }
                for (int i = 0; i < 20 && port_connectable(); i++)
                    Sleep(250);
            }
        }
        if (port_connectable()) {
            if (ui_healthy()) {
                /* Could not end it (e.g. another user's node) but it
                 * serves the wallet: reuse rather than fail. */
                g_node_ready = 1;
                debug_log("reusing already-running CYC node (fallback)");
            } else {
                debug_log("internal port held by another program");
                msgbox("Another program is using the connection CYC Core "
                       "needs, so the wallet cannot start.\n\nClose that "
                       "program (or restart the computer) and open CYC-Qt "
                       "again. Your wallet and chain data are safe.");
                WSACleanup();
                return 1;
            }
        }
    }

    /* Per-monitor DPI awareness (Windows 10 1607+), resolved at
     * runtime so older systems still start. */
    HMODULE user32 = GetModuleHandleW(L"user32.dll");
    if (user32) {
        typedef BOOL(WINAPI * PFN_SetDpiCtx)(HANDLE);
        PFN_SetDpiCtx set_dpi = (PFN_SetDpiCtx)GetProcAddress(
            user32, "SetProcessDpiAwarenessContext");
        if (set_dpi)
            set_dpi((HANDLE)(INT_PTR)-4); /* PER_MONITOR_AWARE_V2 */
    }
    CoInitializeEx(NULL, COINIT_APARTMENTTHREADED);

    WNDCLASSW wc;
    memset(&wc, 0, sizeof(wc));
    wc.lpfnWndProc = wnd_proc;
    wc.hInstance = inst;
    wc.lpszClassName = WINDOW_CLASS;
    /* Blue CY icon from the exe resources: title bar + taskbar. */
    wc.hIcon = LoadIconW(inst, MAKEINTRESOURCEW(1));
    wc.hCursor = LoadCursorW(NULL, (LPCWSTR)IDC_ARROW);
    wc.hbrBackground = CreateSolidBrush(RGB(240, 240, 240));
    RegisterClassW(&wc);

    int width = 1150, height = 780;
    int x = (GetSystemMetrics(SM_CXSCREEN) - width) / 2;
    int y = (GetSystemMetrics(SM_CYSCREEN) - height) / 2;
    if (x < 0) x = 0;
    if (y < 0) y = 0;
    g_hwnd = CreateWindowExW(0, WINDOW_CLASS, L"CYC Core - Wallet",
                             WS_OVERLAPPEDWINDOW, x, y, width, height, NULL,
                             NULL, inst, NULL);
    if (!g_hwnd) return 1;
    HICON small_icon = (HICON)LoadImageW(inst, MAKEINTRESOURCEW(1),
                                         IMAGE_ICON, 16, 16, LR_DEFAULTCOLOR);
    if (small_icon)
        SendMessageW(g_hwnd, WM_SETICON, ICON_SMALL, (LPARAM)small_icon);
    ShowWindow(g_hwnd, show ? show : SW_SHOWNORMAL);
    UpdateWindow(g_hwnd);
    SetTimer(g_hwnd, TIMER_POLL, 500, NULL);

    if (!g_node_ready && !start_node(extra_args)) {
        msgbox("Could not start the CYC node.\n\n"
               "Try unzipping the package again to a normal folder "
               "(for example your Desktop) and double-click CYC-Qt.exe. "
               "Your wallet and chain data are safe.");
        DestroyWindow(g_hwnd);
        WSACleanup();
        return 1;
    }
    if (!start_webview()) {
        msgbox("CYC Core could not open its wallet window.\n\n"
               "Please make sure Microsoft Edge WebView2 Runtime is "
               "installed and up to date, then open CYC-Qt again. "
               "Your wallet and chain data are safe.");
        PostMessageW(g_hwnd, WM_CLOSE, 0, 0);
    }

    MSG msg;
    while (GetMessageW(&msg, NULL, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }
    WSACleanup();
    CoUninitialize();
    if (mutex) CloseHandle(mutex);
    debug_log("CYC-Qt shell exiting");
    return 0;
}
