#!/usr/bin/env python3
"""Conservative local simulation, not an exact container cgroup test.

Limit the child bridge to a single CPU, 256 MiB virtual address space, and
10 ms runnable time per 100 ms period. The DB remains separately provisioned.
SIGSTOP also pauses network waits, so these times are NOT cgroup predictions.
Use the Docker benchmark in CI for exact app CPU and memory settings.
"""
import argparse
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    core = min(os.sched_getaffinity(0))

    def limit():
        os.sched_setaffinity(0, {core})
        resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024,) * 2)

    command = [sys.executable, str(Path(__file__).with_name('latency-benchmark.py')),
               '--postgres', '--rtt-ms', '5', '--single', '8',
               '--stream', '12', '--burst', '12', '--output', args.output]
    child = subprocess.Popen(command, preexec_fn=limit,
                             env={**os.environ, 'MALLOC_ARENA_MAX': '2'})
    try:
        while child.poll() is None:
            os.kill(child.pid, signal.SIGCONT)
            time.sleep(.01)
            if child.poll() is not None:
                break
            os.kill(child.pid, signal.SIGSTOP)
            time.sleep(.09)
    except ProcessLookupError:
        pass
    finally:
        if child.poll() is None:
            os.kill(child.pid, signal.SIGCONT)
            child.terminate()
        code = child.wait()
    return code


if __name__ == '__main__':
    sys.exit(main())
