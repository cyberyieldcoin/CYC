/* CYC-Qt Windows launcher.
 * - Finds bundled python\pythonw.exe and lib\cyc\cycd.py next to this exe.
 * - If a healthy CYC node already serves the UI on 127.0.0.1:28332,
 *   just opens the browser (no second node).
 * - If the port is held by a stale CYC/python process serving a broken
 *   placeholder page, terminates that process and starts a fresh node.
 * - If the port is held by something else, tells the user and stops.
 * - Otherwise starts the node with -open-browser (auto-connects to the
 *   built-in seed node; data dir defaults to %APPDATA%\CYC).
 */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <winsock2.h>
#include <ws2tcpip.h>
#include <iphlpapi.h>
#include <shellapi.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <time.h>
#include <ctype.h>

#define RPC_PORT 28332

static char g_dir[MAX_PATH];

static void msgbox(const char *text) {
    MessageBoxA(NULL, text, "CYC Core", MB_OK | MB_ICONINFORMATION);
}

static int port_connectable(void) {
    SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (s == INVALID_SOCKET) return 0;
    DWORD timeout = 1000;
    setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, (const char *)&timeout, sizeof(timeout));
    setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, (const char *)&timeout, sizeof(timeout));
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(RPC_PORT);
    addr.sin_addr.s_addr = htonl(0x7f000001); /* 127.0.0.1 */
    /* non-blocking connect with 1s budget */
    u_long nb = 1;
    ioctlsocket(s, FIONBIO, &nb);
    int rc = connect(s, (struct sockaddr *)&addr, sizeof(addr));
    if (rc == SOCKET_ERROR && WSAGetLastError() == WSAEWOULDBLOCK) {
        fd_set wf;
        FD_ZERO(&wf);
        FD_SET(s, &wf);
        struct timeval tv = {1, 0};
        rc = (select(0, NULL, &wf, NULL, &tv) > 0) ? 0 : SOCKET_ERROR;
    }
    closesocket(s);
    return rc == 0;
}

/* Returns 1 if the UI page on the RPC port looks like the real wallet UI. */
static int ui_healthy(void) {
    SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (s == INVALID_SOCKET) return 0;
    DWORD timeout = 3000;
    setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, (const char *)&timeout, sizeof(timeout));
    setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, (const char *)&timeout, sizeof(timeout));
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(RPC_PORT);
    addr.sin_addr.s_addr = htonl(0x7f000001);
    if (connect(s, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        closesocket(s);
        return 0;
    }
    const char *req = "GET / HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n";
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
    GetExtendedTcpTable(NULL, &size, FALSE, AF_INET, TCP_TABLE_OWNER_PID_LISTENER, 0);
    if (!size) return 0;
    MIB_TCPTABLE_OWNER_PID *table = (MIB_TCPTABLE_OWNER_PID *)malloc(size);
    if (!table) return 0;
    DWORD pid = 0;
    if (GetExtendedTcpTable(table, &size, FALSE, AF_INET,
                            TCP_TABLE_OWNER_PID_LISTENER, 0) == NO_ERROR) {
        for (DWORD i = 0; i < table->dwNumEntries; i++) {
            if (ntohs((u_short)table->table[i].dwLocalPort) == RPC_PORT) {
                pid = table->table[i].dwOwningPid;
                break;
            }
        }
    }
    free(table);
    return pid;
}

static int pid_looks_like_cyc(DWORD pid) {
    HANDLE h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (!h) return 0;
    char path[MAX_PATH];
    DWORD len = MAX_PATH;
    int ok = QueryFullProcessImageNameA(h, 0, path, &len);
    CloseHandle(h);
    if (!ok) return 0;
    /* case-insensitive substring checks */
    char lower[MAX_PATH];
    size_t i;
    for (i = 0; path[i] && i < MAX_PATH - 1; i++)
        lower[i] = (char)tolower((unsigned char)path[i]);
    lower[i] = '\0';
    return strstr(lower, "python") != NULL || strstr(lower, "cyc") != NULL;
}

static void open_browser(void) {
    char url[128];
    snprintf(url, sizeof(url), "http://127.0.0.1:%d/?v=%lld",
             RPC_PORT, (long long)time(NULL));
    ShellExecuteA(NULL, "open", url, NULL, NULL, SW_SHOWNORMAL);
}

int WINAPI WinMain(HINSTANCE inst, HINSTANCE prev, LPSTR cmdline, int show) {
    (void)inst; (void)prev; (void)show;
    char exe[MAX_PATH];
    if (!GetModuleFileNameA(NULL, exe, MAX_PATH)) return 1;
    strncpy(g_dir, exe, MAX_PATH - 1);
    char *slash = strrchr(g_dir, '\\');
    if (slash) *slash = '\0';

    char pythonw[MAX_PATH], script[MAX_PATH];
    snprintf(pythonw, sizeof(pythonw), "%s\\python\\pythonw.exe", g_dir);
    snprintf(script, sizeof(script), "%s\\lib\\cyc\\cycd.py", g_dir);
    if (GetFileAttributesA(pythonw) == INVALID_FILE_ATTRIBUTES ||
        GetFileAttributesA(script) == INVALID_FILE_ATTRIBUTES) {
        msgbox("CYC Core files are incomplete.\n\n"
               "Please unzip the whole CYC-Core-1.0.0-win64 folder first, "
               "then double-click CYC-Qt.exe inside it. "
               "Do not run it from inside the zip file.");
        return 1;
    }

    WSADATA wsa;
    WSAStartup(MAKEWORD(2, 2), &wsa);

    if (port_connectable()) {
        if (ui_healthy()) {
            open_browser();
            WSACleanup();
            return 0;
        }
        /* Stale/broken node on the port: end it if it is ours. */
        DWORD pid = listening_pid();
        if (pid && pid != GetCurrentProcessId() && pid_looks_like_cyc(pid)) {
            HANDLE h = OpenProcess(PROCESS_TERMINATE, FALSE, pid);
            if (h) {
                TerminateProcess(h, 0);
                CloseHandle(h);
            }
            for (int i = 0; i < 20 && port_connectable(); i++)
                Sleep(500);
        }
        if (port_connectable()) {
            msgbox("Port 28332 is in use by another program, so the CYC "
                   "wallet cannot start.\n\nClose that program (or restart "
                   "the computer) and open CYC-Qt again. "
                   "Your wallet and chain data are safe.");
            WSACleanup();
            return 1;
        }
    }
    WSACleanup();

    char cmd[4096];
    snprintf(cmd, sizeof(cmd), "\"%s\" \"%s\" -open-browser%s%s",
             pythonw, script,
             (cmdline && cmdline[0]) ? " " : "",
             (cmdline && cmdline[0]) ? cmdline : "");
    STARTUPINFOA si;
    PROCESS_INFORMATION pi;
    memset(&si, 0, sizeof(si));
    si.cb = sizeof(si);
    memset(&pi, 0, sizeof(pi));
    SetEnvironmentVariableA("PYTHONDONTWRITEBYTECODE", "1");
    SetEnvironmentVariableA("PYTHONUTF8", "1");
    SetEnvironmentVariableA("PYTHONIOENCODING", "utf-8");
    if (!CreateProcessA(pythonw, cmd, NULL, NULL, FALSE,
                        CREATE_NO_WINDOW, NULL, g_dir, &si, &pi)) {
        char text[512];
        snprintf(text, sizeof(text),
                 "Could not start the CYC node (error %lu).\n\n"
                 "Try unzipping the package again to a normal folder "
                 "(for example your Desktop) and double-click CYC-Qt.exe.",
                 GetLastError());
        msgbox(text);
        return 1;
    }
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return 0;
}
