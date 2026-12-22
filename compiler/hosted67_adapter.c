/* Shared POSIX adapter appended to the compiler-generated application unit. */
#include <errno.h>
#include <signal.h>
#include <sys/select.h>
#include <unistd.h>

typedef struct {
    ssize_t count;
    int error;
} HostedRead;

typedef struct {
    void *context;
    HostedRead (*read)(void *context, uint8_t *buffer, size_t capacity);
    int (*close)(void *context);
    bool (*cancelled)(void *context);
} HostedInput;

typedef enum {
    HOSTED_OK, HOSTED_STREAM_ERROR, HOSTED_READ_ERROR, HOSTED_BAD_READ,
    HOSTED_CANCELLED, HOSTED_CLOSE_ERROR
} HostedStatus;

typedef struct {
    HostedStatus status;
    uint32_t stream_status;
    int read_error;
    int close_error;
} HostedResult;

static HostedResult hosted_consume(HostedInput input, HostedReport *report)
{
    uint8_t buffer[HOSTED_BUFFER_BYTES];
    HostedState state = hosted_start();
    unsigned interrupts = 0;
    for (;;) {
        if (input.cancelled(input.context)) {
            return (HostedResult){.status = HOSTED_CANCELLED};
        }
        HostedRead read = input.read(input.context, buffer, sizeof buffer);
        if (input.cancelled(input.context)) {
            return (HostedResult){.status = HOSTED_CANCELLED};
        }
        if (read.count == -1 && read.error > 0) {
            if (read.error == EINTR && interrupts < 16) {
                ++interrupts;
                continue;
            }
            return (HostedResult){.status = HOSTED_READ_ERROR, .read_error = read.error};
        }
        if (read.error || read.count < 0 || (size_t)read.count > sizeof buffer) {
            return (HostedResult){.status = HOSTED_BAD_READ};
        }
        if (read.count == 0) {
            uint32_t status = hosted_finish(state, report);
            return (HostedResult){.status = status ? HOSTED_STREAM_ERROR : HOSTED_OK,
                                  .stream_status = status};
        }
        uint32_t status = hosted_feed(state, (wz_slice){buffer, (uint64_t)read.count}, &state);
        if (status) {
            return (HostedResult){.status = HOSTED_STREAM_ERROR, .stream_status = status};
        }
    }
}

static HostedResult hosted_run(HostedInput input, HostedReport *report)
{
    HostedResult result = hosted_consume(input, report);
    result.close_error = input.close(input.context);
    if (result.status == HOSTED_OK && input.cancelled(input.context)) {
        result.status = HOSTED_CANCELLED;
    }
    if (result.status == HOSTED_OK && result.close_error) {
        result.status = HOSTED_CLOSE_ERROR;
    }
    return result;
}

static volatile sig_atomic_t hosted_interrupted;
static sigset_t hosted_cancel_signals;

static void hosted_cancel(int signal_number)
{
    (void)signal_number;
    hosted_interrupted = 1;
}

static bool hosted_setup_signals(void)
{
    struct sigaction action = {.sa_handler = hosted_cancel};
    if (sigemptyset(&hosted_cancel_signals) < 0 || sigaddset(&hosted_cancel_signals, SIGINT) < 0 ||
            sigaddset(&hosted_cancel_signals, SIGTERM) < 0 || sigemptyset(&action.sa_mask) < 0 ||
            sigaction(SIGINT, &action, NULL) < 0 || sigaction(SIGTERM, &action, NULL) < 0) {
        return false;
    }
    action.sa_handler = SIG_IGN;
    return sigaction(SIGPIPE, &action, NULL) == 0;
}

static int hosted_wait_stdin(void)
{
    sigset_t previous;
    if (sigprocmask(SIG_BLOCK, &hosted_cancel_signals, &previous) < 0) {
        return errno;
    }
    /* Keep a signal pending across the check and the switch to a blocking wait. */
    int error = EINTR;
    if (!hosted_interrupted) {
        fd_set readable;
        FD_ZERO(&readable);
        FD_SET(STDIN_FILENO, &readable);
        error = pselect(STDIN_FILENO + 1, &readable, NULL, NULL, NULL, &previous) < 0 ? errno : 0;
    }
    if (sigprocmask(SIG_SETMASK, &previous, NULL) < 0) {
        return errno;
    }
    return error;
}

static HostedRead hosted_read_stdin(void *context, uint8_t *buffer, size_t capacity)
{
    (void)context;
    int error = hosted_wait_stdin();
    if (error || hosted_interrupted) {
        return (HostedRead){-1, error ? error : EINTR};
    }
    ssize_t count = read(STDIN_FILENO, buffer, capacity);
    return (HostedRead){count, count == -1 ? errno : 0};
}

static int hosted_close_stdin(void *context)
{
    (void)context;
    return close(STDIN_FILENO) == -1 ? errno : 0;
}

static bool hosted_cancelled(void *context)
{
    (void)context;
    return hosted_interrupted != 0;
}

int main(void)
{
    if (!hosted_setup_signals()) {
        fputs(HOSTED_NAME ": could not configure signals\n", stderr);
        return EXIT_FAILURE;
    }
    const HostedInput input = {NULL, hosted_read_stdin, hosted_close_stdin, hosted_cancelled};
    HostedReport report;
    HostedResult result = hosted_run(input, &report);
    switch (result.status) {
    case HOSTED_STREAM_ERROR:
        hosted_report_stream_error(result.stream_status);
        break;
    case HOSTED_READ_ERROR:
        fprintf(stderr, HOSTED_NAME ": could not read stdin (errno=%d)\n", result.read_error);
        break;
    case HOSTED_BAD_READ:
        fputs(HOSTED_NAME ": invalid read result\n", stderr);
        break;
    case HOSTED_CANCELLED:
        fputs(HOSTED_NAME ": cancelled\n", stderr);
        break;
    case HOSTED_CLOSE_ERROR:
        break;
    case HOSTED_OK: {
        bool written = hosted_write_report(&report);
        int closed = fclose(stdout);
        if (!written || closed == EOF) {
            fputs(HOSTED_NAME ": could not write stdout\n", stderr);
            return EXIT_FAILURE;
        }
        return EXIT_SUCCESS;
    }
    }
    if (result.close_error) {
        fprintf(stderr, HOSTED_NAME ": could not close stdin (errno=%d)\n", result.close_error);
    }
    return EXIT_FAILURE;
}
