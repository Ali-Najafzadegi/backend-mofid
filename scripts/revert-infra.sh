#!/usr/bin/env bash
# Restore the 2026-09-23 baseline captured before any sarkhati sysctl change.
# Baseline file: reports/sysctl-a-20260923.txt
#   net.ipv4.tcp_autocorking = 1
#   net.ipv4.tcp_slow_start_after_idle = 1
#   net.ipv4.tcp_no_metrics_save = 0
#   net.core.busy_poll = 0
#   net.core.busy_read = 0
# The CPU governor was not set: this VPS has no cpufreq driver.
# NIC offloads and coalescing were not changed.
set -euo pipefail
rm -f /etc/sysctl.d/99-sarkhati.conf
sysctl -w net.ipv4.tcp_autocorking=1
sysctl -w net.ipv4.tcp_slow_start_after_idle=1
sysctl -w net.ipv4.tcp_no_metrics_save=0
sysctl -w net.core.busy_poll=0
sysctl -w net.core.busy_read=0
echo "restored baseline; removed /etc/sysctl.d/99-sarkhati.conf if it existed"
