/* POSIX host for the Wootz line scanner, UTF-8 validator and record processors. */
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define MAX_LINE 1048576
#define MAX_BLOCK 65536
#define MAX_PATH_BYTES 4096
#define MAX_DEPTH 64

static uint8_t line[MAX_LINE], block[MAX_BLOCK];
static size_t block_size = MAX_BLOCK;
static enum { HUMAN, JSON, AGENT } mode;
static uint64_t lines;
#if WLOG
#define NAME "wlog"
#define EVENT "failure"
static wz_log81_Report report;
static bool errors_only, summary_only;
#else
#define NAME "wfind"
#define EVENT "match"
static wz_slice pattern;
static const char *extension;
static bool found;
#endif

static wz_slice string_view(const char *s)
{
    return (wz_slice){(const uint8_t *)s, strlen(s)};
}

/* Protect terminals and preserve embedded NULs in JSON strings. */
static void escaped(FILE *out, wz_slice s, bool quote)
{
    if (quote) fputc('"', out);
    size_t start = 0;
    for (size_t i = 0; i < s.len; i++) {
        unsigned b = s.data[i];
        if (b < 32 || b == 127 || b == '\\' || (quote && b == '"')) {
            fwrite(s.data + start, 1, i - start, out);
            if (b == '\\' || b == '"') fprintf(out, "\\%c", b);
            else fprintf(out, "\\u%04x", b);
            start = i + 1;
        }
    }
    fwrite(s.data + start, 1, s.len - start, out);
    if (quote) fputc('"', out);
}

static bool problem(const char *path, uint64_t row, uint64_t column, const char *message)
{
    if (mode == HUMAN) {
        fputs(NAME ": ", stderr);
        escaped(stderr, string_view(path), false);
        if (row) fprintf(stderr, ":%" PRIu64 ":%" PRIu64, row, column);
        fprintf(stderr, ": %s\n", message);
    } else {
        fputs("{\"type\":\"error\",\"path\":", stderr);
        escaped(stderr, string_view(path), true);
        fprintf(stderr, ",\"line\":%" PRIu64 ",\"column\":%" PRIu64 ",\"message\":", row, column);
        escaped(stderr, string_view(message), true);
        fputs("}\n", stderr);
    }
    return false;
}

static bool flush_output(void)
{
    if (fflush(stdout) != EOF && !ferror(stdout)) return true;
    return problem("stdout", 0, 0, "write failed");
}

static void event(const char *path, uint64_t row, uint64_t column, wz_slice data)
{
    if (mode == HUMAN) {
        escaped(stdout, string_view(path), false);
        printf(":%" PRIu64 ":%" PRIu64 ": ", row, column);
        escaped(stdout, data, false);
        putchar('\n');
    } else {
        fputs(mode == JSON ? "{\"type\":\"" EVENT "\",\"path\":" : "[", stdout);
        escaped(stdout, string_view(path), true);
        if (mode == JSON) {
            printf(",\"line\":%" PRIu64 ",\"column\":%" PRIu64 ",\"text\":", row, column);
        } else {
            printf(",%" PRIu64 ",%" PRIu64 ",", row, column);
        }
        escaped(stdout, data, true);
        puts(mode == JSON ? "}" : "]");
    }
}

static bool process_line(const char *path, uint64_t row, size_t length)
{
    wz_slice data = {line, length};
    uint64_t invalid = wz_utf8_error(data);
    if (invalid) return problem(path, row, invalid, "invalid UTF-8");
    if (lines == UINT64_MAX) return problem(path, row, 0, "line count overflow");
    lines++;
#if WLOG
    if (wz_group_line(report, data, &report)) return problem(path, row, 0, "count overflow");
    uint64_t column = summary_only ? 0 : report.f_failure_column;
#else
    uint64_t column = wz_first_match(data, pattern);
    if (column) found = true;
#endif
    if (column) event(path, row, column, data);
    return !ferror(stdout) || problem("stdout", 0, 0, "write failed");
}

static bool consume(int fd, const char *path)
{
    size_t used = 0;
    uint64_t row = 1;
    unsigned retries = 0;
    for (;;) {
        ssize_t n = read(fd, block, block_size);
        if (n < 0 && errno == EINTR && retries++ < 16) continue;
        if (n < 0) return problem(path, row, used + 1, "read failed");
        if (n == 0) return !used || process_line(path, row, used);
        retries = 0;
        size_t offset = 0;
        while (offset < (size_t)n) {
            wz_slice tail = {block + offset, (size_t)n - offset};
            size_t take = wz_line_bytes(tail);
            if (take > MAX_LINE - used)
                return problem(path, row, MAX_LINE + 1, "line exceeds 1048576 bytes");
            memcpy(line + used, tail.data, take);
            used += take;
            offset += take;
            if (take < tail.len) {
                if (used && line[used - 1] == '\r') used--;
                if (!process_line(path, row, used)) return false;
                used = 0;
                offset++;
                if (row == UINT64_MAX) return problem(path, row, 0, "line count overflow");
                row++;
            }
        }
        if (fd == STDIN_FILENO && !flush_output()) return false;
    }
}

static bool visit(int parent, const char *name, const char *path, unsigned depth)
{
    if (wz_utf8_error(string_view(path))) return problem("path", 0, 0, "invalid UTF-8");
    struct stat status;
    if (fstatat(parent, name, &status, AT_SYMLINK_NOFOLLOW) < 0)
        return problem(path, 0, 0, "cannot inspect input");
    bool directory = S_ISDIR(status.st_mode);
    if (!directory && path[strlen(path) - 1] == '/')
        return problem(path, 0, 0, "expected a directory");
#if WLOG
    if (directory) return problem(path, 0, 0, "expected a regular file");
#endif
    if (!directory && !S_ISREG(status.st_mode))
        return depth != 0 || problem(path, 0, 0, "expected a regular file or directory");
#if !WLOG
    if (!directory && extension) {
        size_t n = strlen(name), m = strlen(extension);
        if (n < m || strcmp(name + n - m, extension)) return true;
    }
#endif
    int flags = O_RDONLY | O_NOFOLLOW | O_NONBLOCK | (directory ? O_DIRECTORY : 0);
    int fd = openat(parent, name, flags);
    if (fd < 0) return problem(path, 0, 0, "cannot open input");
    if (!directory) {
        bool ok = fstat(fd, &status) == 0 && S_ISREG(status.st_mode)
            ? consume(fd, path) : problem(path, 0, 0, "input changed");
        if (close(fd) < 0 && ok) return problem(path, 0, 0, "close failed");
        return ok;
    }
    if (depth >= MAX_DEPTH) {
        close(fd);
        return problem(path, 0, 0, "directory nesting limit reached");
    }
    DIR *dir = fdopendir(fd);
    if (!dir) {
        close(fd);
        return problem(path, 0, 0, "cannot open directory");
    }
    bool ok = true;
    while (ok) {
        errno = 0;
        struct dirent *entry = readdir(dir);
        if (!entry) {
            if (errno) ok = problem(path, 0, 0, "cannot read directory");
            break;
        }
        const char *child = entry->d_name;
        if (!strcmp(child, ".") || !strcmp(child, "..")) continue;
        char full[MAX_PATH_BYTES];
        int n = snprintf(full, sizeof full, "%s%s%s", path,
                         path[strlen(path) - 1] == '/' ? "" : "/", child);
        if (n < 0 || (size_t)n >= sizeof full) ok = problem(path, 0, 0, "path too long");
        else ok = visit(fd, child, full, depth + 1);
    }
    if (closedir(dir) < 0 && ok) return problem(path, 0, 0, "close failed");
    return ok;
}

static void cancel(int sig)
{
    /* Do not flush buffered output from the signal handler. */
    _exit(128 + sig);
}

static int usage(FILE *out)
{
#if WLOG
    fputs("Usage: wlog [OPTIONS] [FILE ...]\n"
          "Print failure lines and group UTF-8 records by severity.\n"
          "  --summary  Print totals only\n"
          "  --errors   Print failures only\n", out);
#else
    fputs("Usage: wfind [OPTIONS] PATTERN [FILE|DIR ...]\n"
          "Print each matching UTF-8 line once, with its first byte column.\n"
          "PATTERN is a case-sensitive literal of 1..4096 bytes.\n"
          "  --ext .wz  Only visit files ending in .wz (or another suffix)\n", out);
#endif
    fputs("  --human (default) | --json (JSON Lines) | --agent (compact arrays)\n"
          "  --block-bytes N  Read 1..65536 bytes at a time (default 65536)\n"
          "Use - or omit files for stdin. Use -- to stop option processing.\n"
          "Maximum record size is 1048576 bytes before LF.\n", out);
    return out == stderr || !flush_output() ? 2 : 0;
}

int main(int argc, char **argv)
{
    struct sigaction action = {.sa_handler = cancel};
    if (sigemptyset(&action.sa_mask) || sigaction(SIGINT, &action, NULL) ||
            sigaction(SIGTERM, &action, NULL) || signal(SIGPIPE, SIG_IGN) == SIG_ERR)
        return 2;
    int i = 1;
    for (; i < argc && argv[i][0] == '-' && argv[i][1]; i++) {
        const char *option = argv[i];
        if (!strcmp(option, "--")) { i++; break; }
        if (!strcmp(option, "--help")) return usage(stdout);
        if (!strcmp(option, "--json")) mode = JSON;
        else if (!strcmp(option, "--agent")) mode = AGENT;
        else if (!strcmp(option, "--human")) mode = HUMAN;
#if WLOG
        else if (!strcmp(option, "--errors")) errors_only = true;
        else if (!strcmp(option, "--summary")) summary_only = true;
#else
        else if (!strcmp(option, "--ext") && i + 1 < argc) {
            extension = argv[++i];
            if (!*extension || wz_utf8_error(string_view(extension))) return usage(stderr);
        }
#endif
        else if (!strcmp(option, "--block-bytes") && i + 1 < argc) {
            const char *s = argv[++i];
            if (strspn(s, "0123456789") != strlen(s)) return usage(stderr);
            unsigned long bytes = strtoul(s, NULL, 10);
            if (!bytes || bytes > MAX_BLOCK) return usage(stderr);
            block_size = bytes;
        } else return usage(stderr);
    }
#if WLOG
    if (errors_only && summary_only) return usage(stderr);
#else
    if (i == argc) return usage(stderr);
    pattern = string_view(argv[i++]);
    if (!pattern.len || pattern.len > 4096 || wz_utf8_error(pattern) ||
        wz_line_bytes(pattern) != pattern.len) return usage(stderr);
#endif
    bool ok = true;
    if (i == argc) ok = consume(STDIN_FILENO, "-");
    for (; i < argc && ok; i++) {
        if (!strcmp(argv[i], "-")) {
            ok = consume(STDIN_FILENO, "-");
        } else {
            /* A trailing slash would dereference the final symlink before lstat. */
            char name[MAX_PATH_BYTES];
            size_t length = strlen(argv[i]);
            if (length >= sizeof name) {
                ok = problem("path", 0, 0, "path too long");
                break;
            }
            memcpy(name, argv[i], length + 1);
            while (length > 1 && name[length - 1] == '/') name[--length] = 0;
            ok = visit(AT_FDCWD, name, argv[i], 0);
        }
    }
#if WLOG
    if (ok && !errors_only) {
        const char *format = mode == HUMAN
            ? "lines=%" PRIu64 " info=%" PRIu64 " warnings=%" PRIu64
              " failures=%" PRIu64 " other=%" PRIu64 "\n"
            : mode == JSON
            ? "{\"type\":\"summary\",\"lines\":%" PRIu64 ",\"info\":%" PRIu64
              ",\"warnings\":%" PRIu64 ",\"failures\":%" PRIu64 ",\"other\":%" PRIu64 "}\n"
            : "[\"s\",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 "]\n";
        printf(format, lines, report.f_info, report.f_warnings, report.f_failures, report.f_other);
    }
#endif
    if (!ok || !flush_output()) return 2;
#if !WLOG
    if (!found) return 1;
#endif
    return 0;
}
