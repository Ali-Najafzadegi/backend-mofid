// Stall detector for one cpu: spin on the monotonic clock exactly as the fire
// scheduler does and record every gap between two reads.
//
//   gcc -O2 -o target/cpu-hiccup scripts/cpu-hiccup.c
//   target/cpu-hiccup <cpu> <seconds> [fifo]
//
// A fire shot is dropped when the scheduler wakes more than 1 ms after its
// instant, so a gap of G us covers a shot with probability (G - 1000) / period.
// `miss_ppm` is that probability for a shot at a random instant, in parts per
// million. `run_delay_us` is time this thread was runnable but another task of
// this guest had the cpu; `steal_ms` is time the hypervisor took the vcpu away.
// One JSON line on stdout.
#define _GNU_SOURCE
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/resource.h>

static long long now_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (long long)t.tv_sec * 1000000000LL + t.tv_nsec;
}

static long long run_delay_ns(void) {
    long long run = 0, delay = 0;
    FILE *f = fopen("/proc/thread-self/schedstat", "r");
    if (!f) return -1;
    if (fscanf(f, "%lld %lld", &run, &delay) != 2) delay = -1;
    fclose(f);
    return delay;
}

static long long steal_ticks(int cpu) {
    char want[16], name[16], line[512];
    long long v[8], out = -1;
    snprintf(want, sizeof want, "cpu%d", cpu);
    FILE *f = fopen("/proc/stat", "r");
    if (!f) return -1;
    while (fgets(line, sizeof line, f)) {
        if (sscanf(line, "%15s %lld %lld %lld %lld %lld %lld %lld %lld", name,
                   &v[0], &v[1], &v[2], &v[3], &v[4], &v[5], &v[6], &v[7]) == 9 &&
            strcmp(name, want) == 0) {
            out = v[7];
            break;
        }
    }
    fclose(f);
    return out;
}

int main(int argc, char **argv) {
    if (argc < 3) {
        fprintf(stderr, "usage: %s <cpu> <seconds> [fifo]\n", argv[0]);
        return 2;
    }
    int cpu = atoi(argv[1]);
    double seconds = atof(argv[2]);
    int fifo = argc > 3 && strcmp(argv[3], "fifo") == 0;

    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(cpu, &set);
    if (sched_setaffinity(0, sizeof set, &set) != 0) {
        perror("sched_setaffinity");
        return 1;
    }
    if (fifo) {
        struct sched_param p = {.sched_priority = 50};
        if (sched_setscheduler(0, SCHED_FIFO, &p) != 0) {
            perror("sched_setscheduler");
            return 1;
        }
    }

    struct rusage r0, r1;
    getrusage(RUSAGE_THREAD, &r0);
    long long delay0 = run_delay_ns(), steal0 = steal_ticks(cpu);
    long long start = now_ns(), end = start + (long long)(seconds * 1e9);
    long long prev = start, max_gap = 0, excess_ns = 0;
    long n100 = 0, n500 = 0, n1000 = 0, n3000 = 0;
    while (prev < end) {
        long long t = now_ns();
        long long gap = t - prev;
        if (gap >= 100000) {
            n100++;
            if (gap >= 500000) n500++;
            if (gap >= 1000000) {
                n1000++;
                excess_ns += gap - 1000000;
            }
            if (gap >= 3000000) n3000++;
        }
        if (gap > max_gap) max_gap = gap;
        prev = t;
    }
    long long delay1 = run_delay_ns(), steal1 = steal_ticks(cpu);
    getrusage(RUSAGE_THREAD, &r1);
    double span_ns = (double)(prev - start);
    long tick_ms = 1000 / sysconf(_SC_CLK_TCK);
    printf("{\"cpu\":%d,\"policy\":\"%s\",\"seconds\":%.1f,\"gaps_100us\":%ld,\"gaps_500us\":%ld,"
           "\"gaps_1ms\":%ld,\"gaps_3ms\":%ld,\"max_gap_us\":%lld,\"miss_ppm\":%.0f,"
           "\"run_delay_us\":%lld,\"steal_ms\":%lld,\"preempted\":%ld}\n",
           cpu, fifo ? "fifo" : "other", span_ns / 1e9, n100, n500, n1000, n3000,
           max_gap / 1000, excess_ns / span_ns * 1e6, (delay1 - delay0) / 1000,
           (steal1 - steal0) * tick_ms, r1.ru_nivcsw - r0.ru_nivcsw);
    return 0;
}
