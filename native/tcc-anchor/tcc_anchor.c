#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <stdbool.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <string.h>
#include <sys/select.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

/* Keep this executable's identity and PID stable for macOS TCC attribution.
 *
 *   tcc-anchor [--once] [--pre CMD]... -- command [args...]
 *   tcc-anchor [--pre CMD]...            (no command: stay alive as the anchor)
 *
 * --pre commands run once, in order, through /bin/sh -c before the first worker
 * start; a failing pre command is logged and does not stop the anchor.
 * SIGHUP replaces only the worker; SIGTERM/SIGINT stop it and exit 0. */
extern char **environ;
static volatile sig_atomic_t stopping, restarting;
static sigset_t wait_mask;

#ifndef STOP_GRACE
#define STOP_GRACE 10
#endif
enum { STABLE_UPTIME = 60, MAX_BACKOFF = 30, MAX_PRE = 32 };

static void handle_signal(int signo) {
    if (signo == SIGHUP) restarting = 1;
    if (signo == SIGTERM || signo == SIGINT) stopping = 1;
}

static int set_up_signals(sigset_t *controlled) {
    const int signals[] = {SIGHUP, SIGTERM, SIGINT, SIGCHLD};
    struct sigaction action = {.sa_handler = handle_signal};
    sigemptyset(&action.sa_mask);
    sigemptyset(controlled);
    for (size_t i = 0; i < sizeof signals / sizeof *signals; i++) {
        sigaddset(controlled, signals[i]);
    }
    if (sigprocmask(SIG_BLOCK, controlled, &wait_mask) == -1) return -1;
    for (size_t i = 0; i < sizeof signals / sizeof *signals; i++) {
        sigdelset(&wait_mask, signals[i]);
        if (sigaction(signals[i], &action, NULL) == -1) return -1;
    }
    return 0;
}

static void poll_pending_stop(void) {
    sigset_t pending;
    if (sigpending(&pending) == 0 &&
        (sigismember(&pending, SIGTERM) == 1 || sigismember(&pending, SIGINT) == 1)) stopping = 1;
}

static int wait_signal(const struct timespec *timeout) {
    /* The mask swap is atomic: signals cannot slip between a flag check and sleep. */
    if (pselect(0, NULL, NULL, NULL, timeout, &wait_mask) >= 0 || errno == EINTR) {
        poll_pending_stop();
        return 0;
    }
    perror("tcc-anchor: pselect");
    return -1;
}

static pid_t spawn_child(char **argv, const sigset_t *controlled) {
    pid_t pid = -1;
    posix_spawnattr_t attr;
    int rc = posix_spawnattr_init(&attr);
    if (rc == 0) {
        rc = posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETPGROUP |
                                      POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF);
        if (rc == 0) rc = posix_spawnattr_setpgroup(&attr, 0);
        if (rc == 0) rc = posix_spawnattr_setsigmask(&attr, &wait_mask);
        if (rc == 0) rc = posix_spawnattr_setsigdefault(&attr, controlled);
        if (rc == 0) rc = posix_spawnp(&pid, argv[0], NULL, &attr, argv, environ);
        posix_spawnattr_destroy(&attr);
    }
    if (rc != 0) {
        fprintf(stderr, "tcc-anchor: spawn failed: %s\n", strerror(rc));
        return -1;
    }
    return pid;
}

static struct timespec now(void) {
    struct timespec time;
    clock_gettime(CLOCK_MONOTONIC, &time);
    return time;
}

static struct timespec remaining(struct timespec deadline) {
    struct timespec time = now();
    struct timespec left = {deadline.tv_sec - time.tv_sec, deadline.tv_nsec - time.tv_nsec};
    if (left.tv_nsec < 0) {
        left.tv_sec--;
        left.tv_nsec += 1000000000L;
    }
    if (left.tv_sec < 0) return (struct timespec){0, 0};
    return left;
}

static int child_exited(pid_t pid) {
    siginfo_t info = {0};
    int rc;
    do {
        rc = waitid(P_PID, (id_t)pid, &info, WEXITED | WNOHANG | WNOWAIT);
    } while (rc == -1 && errno == EINTR);
    if (rc == 0) return info.si_pid != 0;
    perror("tcc-anchor: waitid");
    return -1;
}

static void signal_group(pid_t pid, int signo, bool leader_exited) {
    if (kill(-pid, signo) == -1 && errno != ESRCH && !(leader_exited && errno == EPERM)) {
        perror("tcc-anchor: kill");
    }
}

static int supervise_child(pid_t pid, bool once) {
    int exited = 0;
    while (!stopping && (once || !restarting)) {
        exited = child_exited(pid);
        if (exited != 0) break;
        if (wait_signal(NULL) == -1) { exited = -1; break; }
    }
    if (exited == 0) {
        signal_group(pid, SIGTERM, false);
        struct timespec deadline = now();
        deadline.tv_sec += STOP_GRACE;
        for (;;) {
            if (exited == 0) exited = child_exited(pid);
            /* On macOS, kill(-pid, 0) returns EPERM (not ESRCH) when the unreaped zombie leader is the sole member. */
            if (exited < 0 || (exited > 0 && kill(-pid, 0) == -1 && (errno == ESRCH || errno == EPERM))) break;
            struct timespec left = remaining(deadline);
            if (left.tv_sec == 0 && left.tv_nsec == 0) break;
            /* Descendants can leave without waking us via SIGCHLD. */
            const long poll_ns = 50000000L;
            if (exited > 0 && (left.tv_sec > 0 || left.tv_nsec > poll_ns)) {
                left = (struct timespec){0, poll_ns};
            }
            if (wait_signal(&left) == -1) { exited = -1; break; }
        }
    }
    /* Clear remaining group members before reaping and releasing the leader PID. */
    if (exited >= 0) signal_group(pid, SIGKILL, exited > 0);
    else return -1;
    int status;
    pid_t reaped;
    do {
        reaped = waitpid(pid, &status, 0);
    } while (reaped == -1 && errno == EINTR);
    if (reaped == -1) { perror("tcc-anchor: waitpid"); return -1; }
    return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}

static int run_pre_commands(char **commands, int count, const sigset_t *controlled) {
    for (int i = 0; i < count && !stopping; i++) {
        char *shell[] = {"/bin/sh", "-c", commands[i], NULL};
        pid_t pid = spawn_child(shell, controlled);
        int status = pid < 0 ? 127 : supervise_child(pid, true);
        if (status < 0) return -1;
        if (status != 0) fprintf(stderr, "tcc-anchor: pre[%d] exited with status %d\n", i, status);
        poll_pending_stop();
    }
    return 0;
}

static int usage(void) {
    fprintf(stderr, "Usage: tcc-anchor [--once] [--pre shell-command]... -- command [args...]\n"
                    "       tcc-anchor [--pre shell-command]...\n");
    return 2;
}

int main(int argc, char **argv) {
    bool once = false;
    int npre = 0, command_at = -1;
    char *pre[MAX_PRE];
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--once") == 0) {
            once = true;
        } else if (strcmp(argv[i], "--pre") == 0 && i + 1 < argc && npre < MAX_PRE) {
            pre[npre++] = argv[++i];
        } else if (strcmp(argv[i], "--") == 0 && i + 1 < argc) {
            command_at = i + 1;
            break;
        } else {
            return usage();
        }
    }
    if (once && command_at < 0) return usage();
    sigset_t controlled;
    if (set_up_signals(&controlled) == -1) { perror("tcc-anchor: signal setup"); return 1; }
    if (run_pre_commands(pre, npre, &controlled) == -1) return 1;
    if (command_at < 0) {
        while (!stopping) if (wait_signal(NULL) == -1) return 1;
        return 0;
    }
    char **command = argv + command_at;

    int backoff = 1;
    for (;;) {
        poll_pending_stop();
        if (stopping) break;
        restarting = 0;
        struct timespec started = now();
        pid_t pid = spawn_child(command, &controlled);
        int status = pid < 0 ? 127 : supervise_child(pid, once);
        if (status < 0) return 1;
        poll_pending_stop();
        if (stopping) break;
        if (once) return status;
        if (restarting) { backoff = 1; continue; }

        struct timespec ended = now();
        started.tv_sec += STABLE_UPTIME;
        if (ended.tv_sec > started.tv_sec ||
            (ended.tv_sec == started.tv_sec && ended.tv_nsec >= started.tv_nsec)) backoff = 1;
        fprintf(stderr, "tcc-anchor: worker exited with status %d; retrying in %ds\n", status, backoff);
        ended.tv_sec += backoff;
        while (!stopping && !restarting) {
            struct timespec left = remaining(ended);
            if (left.tv_sec == 0 && left.tv_nsec == 0) break;
            if (wait_signal(&left) == -1) return 1;
        }
        backoff = restarting ? 1 : (backoff >= MAX_BACKOFF / 2 ? MAX_BACKOFF : backoff * 2);
    }
    return 0;
}
