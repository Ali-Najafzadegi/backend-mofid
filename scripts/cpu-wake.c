// How late does a sleeping thread run after it is woken from another cpu?
// This is the fire engine's hand-off: the scheduler thread (spinning on its
// own cpu) queues a shot, and the network thread (asleep in epoll on the I/O
// cpu) has to wake and write it.
//
//   gcc -O2 -pthread -o target/cpu-wake scripts/cpu-wake.c
//   target/cpu-wake <waker_cpu> <sleeper_cpu> <wakes> <period_ms> [awake]
//
// `awake` adds a SCHED_IDLE thread that spins on the sleeper's cpu, so the
// vcpu never halts; any woken thread takes the cpu from it at once.
// One JSON line on stdout, latencies in microseconds.
#define _GNU_SOURCE
#include <pthread.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/eventfd.h>

static int efd, sleeper_cpu, wakes;
static volatile long long sent_ns;
static volatile int done;
static long long *lat;

static long long now_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (long long)t.tv_sec * 1000000000LL + t.tv_nsec;
}

static void pin(int cpu) {
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(cpu, &set);
    if (sched_setaffinity(0, sizeof set, &set) != 0) {
        perror("sched_setaffinity");
        exit(1);
    }
}

static void *sleeper(void *arg) {
    (void)arg;
    pin(sleeper_cpu);
    for (int i = 0; i < wakes; i++) {
        uint64_t v;
        if (read(efd, &v, sizeof v) != sizeof v) break;
        lat[i] = now_ns() - sent_ns;
    }
    return NULL;
}

static void *keep_awake(void *arg) {
    (void)arg;
    pin(sleeper_cpu);
    struct sched_param p = {.sched_priority = 0};
    if (sched_setscheduler(0, SCHED_IDLE, &p) != 0) perror("SCHED_IDLE");
    while (!done) {
    }
    return NULL;
}

static int cmp(const void *a, const void *b) {
    long long x = *(const long long *)a, y = *(const long long *)b;
    return x < y ? -1 : x > y;
}

int main(int argc, char **argv) {
    if (argc < 5) {
        fprintf(stderr, "usage: %s <waker_cpu> <sleeper_cpu> <wakes> <period_ms> [awake]\n", argv[0]);
        return 2;
    }
    int waker_cpu = atoi(argv[1]);
    sleeper_cpu = atoi(argv[2]);
    wakes = atoi(argv[3]);
    long long period_ns = atoll(argv[4]) * 1000000LL;
    int awake = argc > 5 && strcmp(argv[5], "awake") == 0;
    lat = calloc(wakes, sizeof *lat);
    efd = eventfd(0, 0);
    pthread_t ts, tk;
    pthread_create(&ts, NULL, sleeper, NULL);
    if (awake) pthread_create(&tk, NULL, keep_awake, NULL);
    pin(waker_cpu);
    long long next = now_ns() + period_ns;
    for (int i = 0; i < wakes; i++) {
        while (now_ns() < next) {
        }
        uint64_t one = 1;
        sent_ns = now_ns();
        if (write(efd, &one, sizeof one) != sizeof one) return 1;
        next += period_ns;
    }
    pthread_join(ts, NULL);
    done = 1;
    if (awake) pthread_join(tk, NULL);
    qsort(lat, wakes, sizeof *lat, cmp);
    long over500 = 0, over1000 = 0;
    for (int i = 0; i < wakes; i++) {
        if (lat[i] >= 500000) over500++;
        if (lat[i] >= 1000000) over1000++;
    }
    printf("{\"waker_cpu\":%d,\"sleeper_cpu\":%d,\"awake\":%s,\"wakes\":%d,\"p50_us\":%lld,"
           "\"p99_us\":%lld,\"max_us\":%lld,\"over_500us\":%ld,\"over_1ms\":%ld}\n",
           waker_cpu, sleeper_cpu, awake ? "true" : "false", wakes, lat[wakes / 2] / 1000,
           lat[wakes * 99 / 100] / 1000, lat[wakes - 1] / 1000, over500, over1000);
    return 0;
}
