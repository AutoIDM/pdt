#include <windows.h>
#include <cwchar>
#include <cwctype>
#include <string>

#define WIDEN(x) L## #x
#define VERSION_TEXT(x) WIDEN(x)

namespace {

const wchar_t* VERSION = VERSION_TEXT(PDT_VERSION);
const char* NEEDS_UV = "pdt needs uv. Install it with: winget install astral-sh.uv\n"
                       "Then open a new PowerShell window and run pdt again.\n";
const DWORD TICK_MS = 250;

HANDLE err = GetStdHandle(STD_ERROR_HANDLE);

void write(const std::string& text) {
    DWORD wrote = 0;
    WriteFile(err, text.data(), static_cast<DWORD>(text.size()), &wrote, nullptr);
}

std::string padded(const std::string& text, size_t width) {
    return text.size() < width ? text + std::string(width - text.size(), ' ') : text;
}

std::wstring environment(const wchar_t* name) {
    DWORD size = GetEnvironmentVariableW(name, nullptr, 0);
    if (!size) return L"";
    std::wstring value(size, L'\0');
    value.resize(GetEnvironmentVariableW(name, &value[0], size));
    return value;
}

bool is_file(const std::wstring& path) {
    DWORD attributes = GetFileAttributesW(path.c_str());
    return attributes != INVALID_FILE_ATTRIBUTES && !(attributes & FILE_ATTRIBUTE_DIRECTORY);
}

bool at_least(const wchar_t* installed, const wchar_t* wanted) {
    while (iswdigit(*installed) || iswdigit(*wanted)) {
        wchar_t* end = nullptr;
        unsigned long have = iswdigit(*installed) ? wcstoul(installed, &end, 10) : 0;
        if (end) installed = *end == L'.' ? end + 1 : end;
        end = nullptr;
        unsigned long want = iswdigit(*wanted) ? wcstoul(wanted, &end, 10) : 0;
        if (end) wanted = *end == L'.' ? end + 1 : end;
        if (have != want) return have > want;
    }
    return true;
}

bool pdt_at_least_launcher_version(const std::wstring& home) {
    WIN32_FIND_DATAW found;
    HANDLE search = FindFirstFileW((home + L"\\tools\\pdt-cli\\Lib\\site-packages\\pdt_cli-*.dist-info").c_str(), &found);
    if (search == INVALID_HANDLE_VALUE) return false;
    bool ok = false;
    do {
        if (found.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) ok = ok || at_least(found.cFileName + wcslen(L"pdt_cli-"), VERSION);
    } while (FindNextFileW(search, &found));
    FindClose(search);
    return ok;
}

// The folder that holds this program. winget starts it through a symbolic link, so this follows the link.
std::wstring own_folder() {
    wchar_t self[MAX_PATH];
    DWORD length = GetModuleFileNameW(nullptr, self, MAX_PATH);
    if (!length || length >= MAX_PATH) return L"";
    HANDLE file = CreateFileW(self, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, nullptr);
    if (file == INVALID_HANDLE_VALUE) return L"";
    wchar_t target[MAX_PATH];
    length = GetFinalPathNameByHandleW(file, target, MAX_PATH, FILE_NAME_NORMALIZED);
    CloseHandle(file);
    if (!length || length >= MAX_PATH) return L"";
    std::wstring folder(target, length);
    if (folder.rfind(L"\\\\?\\", 0) == 0) folder.erase(0, 4);
    return folder.substr(0, folder.find_last_of(L'\\') + 1);
}

std::wstring find_uv() {
    std::wstring path = environment(L"PATH");
    wchar_t found[MAX_PATH];
    if (!path.empty() && SearchPathW(path.c_str(), L"uv.exe", nullptr, MAX_PATH, found, nullptr)) return found;
    return L"";
}

// The arguments after the program name, as CommandLineToArgvW splits it: a quoted name ends at the
// next quote, an unquoted one at the first space or tab.
const wchar_t* arguments() {
    const wchar_t* line = GetCommandLineW();
    if (*line == L'"') {
        ++line;
        while (*line && *line != L'"') ++line;
        if (*line) ++line;
    } else {
        while (*line && *line != L' ' && *line != L'\t') ++line;
    }
    return line;
}

DWORD run(std::wstring command) {
    STARTUPINFOW startup = {sizeof(startup)};
    PROCESS_INFORMATION process = {};
    if (!CreateProcessW(nullptr, &command[0], nullptr, nullptr, FALSE, 0, nullptr, nullptr, &startup, &process)) {
        write("Could not start pdt, error " + std::to_string(GetLastError()) + "\n");
        return 1;
    }
    CloseHandle(process.hThread);
    WaitForSingleObject(process.hProcess, INFINITE);
    DWORD code = 1;
    GetExitCodeProcess(process.hProcess, &code);
    CloseHandle(process.hProcess);
    return code;
}

void drain(HANDLE pipe, std::string& output) {
    DWORD available = 0;
    while (PeekNamedPipe(pipe, nullptr, 0, nullptr, &available, nullptr) && available) {
        char chunk[4096];
        DWORD got = 0;
        if (!ReadFile(pipe, chunk, available < sizeof(chunk) ? available : static_cast<DWORD>(sizeof(chunk)), &got, nullptr) || !got) break;
        output.append(chunk, got);
    }
}

bool install(const std::wstring& uv, const std::wstring& home) {
    ULONGLONG started = GetTickCount64();
    auto seconds = [&] { return std::to_string((GetTickCount64() - started) / 1000); };
    std::wstring command = L"\"" + uv + L"\" tool install --python 3.12 --compile-bytecode \"pdt-cli>=" + VERSION + L"\"";

    std::wstring uv_environment;
    wchar_t* strings = GetEnvironmentStringsW();
    for (const wchar_t* entry = strings; *entry; entry += wcslen(entry) + 1) {
        if (_wcsnicmp(entry, L"UV_TOOL_DIR=", 12) && _wcsnicmp(entry, L"UV_TOOL_BIN_DIR=", 16)) uv_environment.append(entry) += L'\0';
    }
    FreeEnvironmentStringsW(strings);
    uv_environment += L"UV_TOOL_DIR=" + home + L"\\tools" + L'\0';
    uv_environment += L"UV_TOOL_BIN_DIR=" + home + L"\\bin" + L'\0';

    SECURITY_ATTRIBUTES inherit = {sizeof(inherit), nullptr, TRUE};
    HANDLE read = nullptr, write_end = nullptr;
    if (!CreatePipe(&read, &write_end, &inherit, 0)) return false;
    SetHandleInformation(read, HANDLE_FLAG_INHERIT, 0);
    HANDLE nul = CreateFileW(L"NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, &inherit, OPEN_EXISTING, 0, nullptr);
    STARTUPINFOW startup = {sizeof(startup)};
    startup.dwFlags = STARTF_USESTDHANDLES;
    startup.hStdInput = nul;
    startup.hStdOutput = write_end;
    startup.hStdError = write_end;
    PROCESS_INFORMATION process = {};
    BOOL launched = CreateProcessW(nullptr, &command[0], nullptr, nullptr, TRUE, CREATE_UNICODE_ENVIRONMENT, &uv_environment[0], nullptr, &startup, &process);
    DWORD error = GetLastError();
    CloseHandle(write_end);
    if (nul != INVALID_HANDLE_VALUE) CloseHandle(nul);

    DWORD mode = 0;
    bool tty = GetConsoleMode(err, &mode) != 0;
    if (!tty) write("Setting up pdt: started\n");
    std::string shown, output;
    DWORD code = 1;
    if (launched) {
        for (;;) {
            if (tty) {
                std::string line = "Setting up pdt (" + seconds() + "s)";
                write("\r" + padded(line, shown.size()));
                shown = line;
            }
            bool exited = WaitForSingleObject(process.hProcess, TICK_MS) == WAIT_OBJECT_0;
            drain(read, output);
            if (exited) break;
        }
        GetExitCodeProcess(process.hProcess, &code);
        CloseHandle(process.hThread);
        CloseHandle(process.hProcess);
    } else {
        output = "Could not start uv, error " + std::to_string(error) + "\n";
    }
    CloseHandle(read);
    bool ok = code == 0;
    std::string end = "Setting up pdt: " + std::string(ok ? "done" : "failed") + " (" + seconds() + "s)";
    write((tty ? "\r" : "") + padded(end, shown.size()) + "\n");
    if (!ok) write(output);
    return ok;
}

}  // namespace

int wmain() {
    // Ctrl+C reaches every process on the console. The launcher ignores it and waits, so pdt decides
    // how to stop and the launcher returns its exit code. A handler, unlike SetConsoleCtrlHandler(NULL),
    // is not inherited by the child.
    SetConsoleCtrlHandler([](DWORD) -> BOOL { return TRUE; }, TRUE);

    std::wstring local = environment(L"LOCALAPPDATA");
    if (local.empty()) {
        write("pdt needs the LOCALAPPDATA environment variable.\n");
        return 1;
    }
    std::wstring home = local + L"\\AutoIDM\\pdt";
    // pdt runs uv from the PATH, so the x64 uv beside the launcher goes first: it gives an x64 Python,
    // which has a wheel for every package pdt needs, also on Windows ARM64.
    std::wstring folder = own_folder();
    if (!folder.empty() && is_file(folder + L"uv.exe")) {
        SetEnvironmentVariableW(L"PATH", (folder.substr(0, folder.size() - 1) + L";" + environment(L"PATH")).c_str());
    }
    // uv writes the dist-info before bin\pdt.exe, so a setup that was stopped can leave only the dist-info.
    if (!pdt_at_least_launcher_version(home) || !is_file(home + L"\\bin\\pdt.exe")) {
        std::wstring uv = find_uv();
        if (uv.empty()) {
            write(NEEDS_UV);
            return 1;
        }
        if (!install(uv, home)) return 1;
    }
    return static_cast<int>(run(L"\"" + home + L"\\bin\\pdt.exe\"" + arguments()));
}
