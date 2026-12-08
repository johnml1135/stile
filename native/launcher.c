/* stile native launcher: git.exe and stile.exe for Git Bash's bin directory on Windows.
 *
 * Windows runs a file by extension, so the extensionless sh shim could not be started by ShellExecute or
 * CreateProcess. This is the same logic as templates/git-shim.sh as a real executable. It is machine-independent:
 * everything machine-specific is read from the file <this exe>.stile (UTF-8, key=value lines, `#` comments) that
 * `stile install` writes next to it, so one prebuilt binary serves every machine and the digest lives in the text file.
 *
 * Keys:   mode=git|stile
 *         real=<path of the real git.exe>          (git)
 *         python=<python.exe>                      (both)
 *         app=<the app copy `current` directory>   (both; becomes PYTHONPATH)
 *         subs=<sub1|sub2|...>                     (git: subcommands that go through the guard)
 *
 * The arguments are never re-parsed on the way through: the child's command line is our own, minus argv[0], byte for
 * byte (CreateProcess takes a string, so no cmd.exe is involved). The child inherits stdin, stdout and stderr, its exit
 * code is ours, and Ctrl-C is left to the child. Console subsystem, so a console parent waits for us and a GUI parent
 * gets no window of our own (the child shares our console or none).
 *
 * Built with no C runtime (see build.cmd): only kernel32 is imported.
 */
#include <windows.h>

#define MAXC 32768

static HANDLE g_err, g_job;

static int slen(const wchar_t *s) { int n = 0; while (s[n]) n++; return n; }
static void scpy(wchar_t *d, const wchar_t *s) { while ((*d++ = *s++)) {} }
static void scat(wchar_t *d, const wchar_t *s) { scpy(d + slen(d), s); }

static void say(const wchar_t *a, const wchar_t *b) {
    static wchar_t buf[2000]; static char u8[6100];
    DWORD n, mode; int len, k;
    buf[0] = 0;
    /* bounded: a long path is cut, never overflows */
    { const wchar_t *parts[4]; int i; parts[0] = L"stile: "; parts[1] = a; parts[2] = b; parts[3] = L"\r\n";
      len = 0;
      for (i = 0; i < 4; i++) if (parts[i]) { const wchar_t *q = parts[i];
          while (*q && len < 1990) buf[len++] = *q++; }
      if (len >= 1990) { buf[len - 2] = L'\r'; buf[len - 1] = L'\n'; }
      buf[len] = 0; }
    if (GetConsoleMode(g_err, &mode)) { WriteConsoleW(g_err, buf, len, &n, 0); return; }
    k = WideCharToMultiByte(CP_UTF8, 0, buf, len, u8, sizeof u8, 0, 0);  /* a pipe or file gets UTF-8 */
    if (k > 0) WriteFile(g_err, u8, k, &n, 0);
}

static BOOL WINAPI ignore_ctrl(DWORD t) { (void)t; return TRUE; }  /* the child gets the same signal and decides */

static int exists(const wchar_t *p) { DWORD a = GetFileAttributesW(p); return a != INVALID_FILE_ATTRIBUTES; }

/* config value for `key` (a wide literal) from the UTF-8 text `txt`; empty string when absent */
static void cfg_get(const char *txt, const char *key, wchar_t *out) {
    int kl = 0; out[0] = 0;
    while (key[kl]) kl++;
    while (*txt) {
        const char *ln = txt; int len = 0;
        while (ln[len] && ln[len] != '\n') len++;
        txt = ln + len + (ln[len] ? 1 : 0);
        if (len && ln[len - 1] == '\r') len--;
        if (ln[0] == '#' || len <= kl || ln[kl] != '=') continue;
        { int i, ok = 1; for (i = 0; i < kl; i++) if (ln[i] != key[i]) ok = 0; if (!ok) continue; }
        { int n = MultiByteToWideChar(CP_UTF8, 0, ln + kl + 1, len - kl - 1, out, MAXC - 1); out[n < 0 ? 0 : n] = 0; }
        return;
    }
}

/* Next argument of `p` under the CommandLineToArgvW rules into `out`; returns the position after it, 0 at the end. */
static const wchar_t *next_arg(const wchar_t *p, wchar_t *out) {
    int inq = 0, n = 0;
    while (*p == L' ' || *p == L'\t') p++;
    if (!*p) return 0;
    for (;;) {
        int bs = 0;
        while (*p == L'\\') { bs++; p++; }
        if (*p == L'"') {
            int i; for (i = 0; i < bs / 2; i++) out[n++] = L'\\';
            if (bs & 1) out[n++] = L'"';
            else if (inq && p[1] == L'"') { out[n++] = L'"'; p++; }
            else inq = !inq;
            p++;
        } else {
            int i; for (i = 0; i < bs; i++) out[n++] = L'\\';
            if (!*p || (!inq && (*p == L' ' || *p == L'\t'))) break;
            out[n++] = *p++;
        }
    }
    out[n] = 0;
    return p;
}

static int is_global_with_value(const wchar_t *a) {
    static const wchar_t *g[] = {L"-C", L"-c", L"--git-dir", L"--work-tree", L"--namespace", L"--exec-path",
                                 L"--config-env", L"--super-prefix"};
    int i, j;
    for (i = 0; i < 8; i++) { for (j = 0; g[i][j] && a[j] == g[i][j]; j++) {} if (!g[i][j] && !a[j]) return 1; }
    return 0;
}

static int in_subs(const wchar_t *sub, const wchar_t *subs) {
    int sl = slen(sub);
    if (!sl) return 0;
    while (*subs) {
        int n = 0;
        while (subs[n] && subs[n] != L'|') n++;
        if (n == sl) { int i, ok = 1; for (i = 0; i < n; i++) if (subs[i] != sub[i]) ok = 0; if (ok) return 1; }
        subs += n + (subs[n] ? 1 : 0);
    }
    return 0;
}

static int run(wchar_t *cmd, const wchar_t *program) {
    STARTUPINFOW si; PROCESS_INFORMATION pi; DWORD code = 1;
    SecureZeroMemory(&si, sizeof si);
    si.cb = sizeof si;
    si.dwFlags = STARTF_USESTDHANDLES;  /* hand the same three handles on explicitly: works with or without a console */
    si.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
    si.hStdOutput = GetStdHandle(STD_OUTPUT_HANDLE);
    si.hStdError = GetStdHandle(STD_ERROR_HANDLE);
    if (!CreateProcessW(program, cmd, 0, 0, TRUE, CREATE_SUSPENDED, 0, 0, &si, &pi)) {
        say(L"cannot start ", program); return 127;
    }
    /* A job that kills its members when we die, so a caller that kills git.exe on a timeout kills the real git or
     * python too (the sh shim exec'd, so there was nothing left behind). Failure (an old Windows, a job that forbids
     * nesting) only loses that: the call still runs. */
    {
        HANDLE job = CreateJobObjectW(0, 0);
        if (job) {
            JOBOBJECT_EXTENDED_LIMIT_INFORMATION li;
            SecureZeroMemory(&li, sizeof li);
            li.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            if (SetInformationJobObject(job, JobObjectExtendedLimitInformation, &li, sizeof li))
                if (AssignProcessToJobObject(job, pi.hProcess)) g_job = job;  /* the handle stays open until we exit */
        }
    }
    ResumeThread(pi.hThread);
    WaitForSingleObject(pi.hProcess, INFINITE);
    GetExitCodeProcess(pi.hProcess, &code);
    if (g_job) {  /* a normal exit: drop kill-on-close so detached descendants (git gc --auto, fsmonitor) live on */
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION li;
        SecureZeroMemory(&li, sizeof li);
        SetInformationJobObject(g_job, JobObjectExtendedLimitInformation, &li, sizeof li);
    }
    CloseHandle(pi.hProcess); CloseHandle(pi.hThread);
    return (int)code;
}

void mainCRTStartup(void) {
    static wchar_t self[MAXC], cfgpath[MAXC], mode[64], real[MAXC], py[MAXC], app[MAXC], subs[MAXC], arg[MAXC],
                   cmd[MAXC * 2], prog[MAXC];
    static char txt[65536];
    const wchar_t *cl = GetCommandLineW(), *tail, *p;
    HANDLE f; DWORD got = 0;
    int is_git, code;

    g_err = GetStdHandle(STD_ERROR_HANDLE);
    SetConsoleCtrlHandler(ignore_ctrl, TRUE);
    GetModuleFileNameW(0, self, MAXC);
    scpy(cfgpath, self); scat(cfgpath, L".stile");
    f = CreateFileW(cfgpath, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, 0, OPEN_EXISTING, 0, 0);
    if (f == INVALID_HANDLE_VALUE) { say(L"no config file ", cfgpath); ExitProcess(127); }
    ReadFile(f, txt, sizeof txt - 1, &got, 0); CloseHandle(f); txt[got] = 0;
    cfg_get(txt, "mode", mode); cfg_get(txt, "real", real); cfg_get(txt, "python", py);
    cfg_get(txt, "app", app); cfg_get(txt, "subs", subs);
    is_git = mode[0] == L'g';

    /* tail = our command line after argv[0], verbatim (it begins with the separating blanks, or is empty) */
    p = next_arg(cl, arg);
    tail = p ? p : cl + slen(cl);

    if (is_git) {
        int skip = 0, guarded = 0;
        static wchar_t sub[MAXC]; sub[0] = 0;
        for (p = next_arg(tail, arg); p; p = next_arg(p, arg)) {
            if (skip) { skip = 0; continue; }
            if (is_global_with_value(arg)) { skip = 1; continue; }
            if (arg[0] == L'-') continue;
            scpy(sub, arg); break;
        }
        guarded = in_subs(sub, subs);
        if (guarded && !exists(py)) guarded = 0;
        if (guarded) {
            static wchar_t chk[MAXC]; scpy(chk, app); scat(chk, L"\\stile\\__init__.py");
            if (!exists(chk)) { say(L"the app copy is missing, so this git call ran unguarded", 0); guarded = 0; }
        }
        if (guarded) {
            SetEnvironmentVariableW(L"PYTHONPATH", app);
            scpy(prog, py);
            scpy(cmd, L"\""); scat(cmd, py); scat(cmd, L"\" -P -m stile.guard.shim --real \"");
            scat(cmd, real); scat(cmd, L"\" --"); scat(cmd, tail);
        } else {
            scpy(prog, real);
            scpy(cmd, L"\""); scat(cmd, real); scat(cmd, L"\""); scat(cmd, tail);
        }
    } else {  /* stile: the Windows python on the app copy, as bin/stile.cmd does */
        static wchar_t ov[MAXC];
        if (GetEnvironmentVariableW(L"STILE_PYTHON", ov, MAXC) && ov[0]) scpy(py, ov);
        SetEnvironmentVariableW(L"PYTHONPATH", app);
        scpy(prog, py);
        scpy(cmd, L"\""); scat(cmd, py); scat(cmd, L"\" -P -m stile"); scat(cmd, tail);
    }
    code = run(cmd, prog);
    ExitProcess((UINT)code);
}
