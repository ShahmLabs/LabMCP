#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <shlobj.h>

#define PIPE_NAME L"\\\\.\\pipe\\ShahmLabs.LabMCP.v1"
#define HOST L"D:\\Projects\\LabMCP\\.venv\\Scripts\\LabMCP.Shared.exe"

static BOOL trusted(HANDLE pipe) {
    ULONG pid;
    if (!GetNamedPipeServerProcessId(pipe, &pid)) return FALSE;
    HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (!process) return FALSE;
    WCHAR path[MAX_PATH];
    DWORD size = MAX_PATH;
    BOOL ok = QueryFullProcessImageNameW(process, 0, path, &size);
    CloseHandle(process);
    if (!ok) return FALSE;
    HANDLE a = CreateFileW(path, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                           NULL, OPEN_EXISTING, 0, NULL);
    HANDLE b = CreateFileW(HOST, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                           NULL, OPEN_EXISTING, 0, NULL);
    BY_HANDLE_FILE_INFORMATION x, y;
    ok = GetFileInformationByHandle(a, &x) && GetFileInformationByHandle(b, &y)
        && x.dwVolumeSerialNumber == y.dwVolumeSerialNumber
        && x.nFileIndexHigh == y.nFileIndexHigh && x.nFileIndexLow == y.nFileIndexLow;
    CloseHandle(a);
    CloseHandle(b);
    return ok;
}

static DWORD WINAPI pump(void *arg) {
    HANDLE pipe = arg;
    HANDLE in = GetStdHandle(STD_INPUT_HANDLE);
    OVERLAPPED ov = {0};
    ov.hEvent = CreateEventW(NULL, TRUE, FALSE, NULL);
    char data[16384];
    DWORD n, sent;
    while (ReadFile(in, data, sizeof data, &n, NULL) && n) {
        if (!WriteFile(pipe, data, n, NULL, &ov) && GetLastError() != ERROR_IO_PENDING) break;
        if (!GetOverlappedResult(pipe, &ov, &sent, TRUE) || sent != n) break;
    }
    ExitProcess(0);
}

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE previous, PWSTR args, int show) {
    if (*args || IsUserAnAdmin() || GetFileType(GetStdHandle(STD_INPUT_HANDLE)) != FILE_TYPE_PIPE)
        return 2;
    HANDLE pipe = INVALID_HANDLE_VALUE;
    for (int i = 0; i < 150; ++i) {
        pipe = CreateFileW(PIPE_NAME, GENERIC_READ | GENERIC_WRITE, 0, NULL,
            OPEN_EXISTING, FILE_FLAG_OVERLAPPED | SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION, NULL);
        if (pipe != INVALID_HANDLE_VALUE) break;
        if (i == 0 && GetLastError() == ERROR_FILE_NOT_FOUND) {
            STARTUPINFOW si = {sizeof si};
            PROCESS_INFORMATION pi;
            if (CreateProcessW(HOST, NULL, NULL, NULL, FALSE, CREATE_NO_WINDOW,
                               NULL, L"D:\\Projects\\LabMCP", &si, &pi)) {
                CloseHandle(pi.hProcess);
                CloseHandle(pi.hThread);
            }
        }
        Sleep(100);
    }
    if (pipe == INVALID_HANDLE_VALUE || !trusted(pipe)) return 3;
    if (!CreateThread(NULL, 0, pump, pipe, 0, NULL)) return 4;
    HANDLE out = GetStdHandle(STD_OUTPUT_HANDLE);
    OVERLAPPED ov = {0};
    ov.hEvent = CreateEventW(NULL, TRUE, FALSE, NULL);
    char data[16384];
    DWORD n, sent;
    while (ReadFile(pipe, data, sizeof data, NULL, &ov) || GetLastError() == ERROR_IO_PENDING) {
        if (!GetOverlappedResult(pipe, &ov, &n, TRUE) || !n) break;
        if (!WriteFile(out, data, n, &sent, NULL) || sent != n) break;
    }
    return 0;
}
