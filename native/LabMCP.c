// Run the installed stdio server in one process, keeping the virtual environment's interpreter identity.
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <shlobj.h>
#include <Python.h>

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE previous, PWSTR args, int show)
{
    #ifdef SHARED
    if (*args || IsUserAnAdmin()) return 2;
    #else
    if (*args || IsUserAnAdmin() || GetFileType(GetStdHandle(STD_INPUT_HANDLE)) != FILE_TYPE_PIPE)
        return 2;
    #endif
    if (!LoadLibraryExW(L"C:\\Program Files\\Python313\\python313.dll", NULL,
                        LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32))
        return 3;

    #ifdef SHARED
    wchar_t *argv[] = { L"D:\\Projects\\LabMCP\\shared.py" };
    #else
    wchar_t *argv[] = { L"D:\\Projects\\LabMCP\\server.py" };
    #endif
    PyConfig config;
    PyConfig_InitIsolatedConfig(&config);
    config.write_bytecode = 0;
    PyStatus status = PyConfig_SetArgv(&config, 1, argv);
    if (!PyStatus_Exception(status))
        status = PyConfig_SetString(&config, &config.executable, L"D:\\Projects\\LabMCP\\.venv\\Scripts\\python.exe");
    if (!PyStatus_Exception(status))
        status = PyConfig_SetString(&config, &config.run_filename, argv[0]);
    if (!PyStatus_Exception(status)) status = Py_InitializeFromConfig(&config);
    PyConfig_Clear(&config);
    if (PyStatus_Exception(status)) return 4;
    return Py_RunMain();
}
