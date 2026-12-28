"""Resource-aware admission and subprocess supervision."""
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress

MIB = 1024 * 1024


def available_memory():
    if sys.platform == "linux":
        with open("/proc/meminfo") as stream:
            for line in stream:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    if sys.platform == "darwin":
        data = subprocess.check_output(["/usr/bin/vm_stat"], text=True, timeout=3)
        size = int(re.search(r"page size of (\d+)", data)[1])
        pages = re.findall(r"Pages (?:free|inactive|speculative):\s+(\d+)", data)
        return sum(map(int, pages)) * size // MIB
    return None


class Governor:
    def __init__(self, folder, args):
        self.folder = folder
        self.args = args
        self.reserve = args.min_free_mib * MIB
        if args.disk_budget_mib:
            self.reserve = max(self.reserve, shutil.disk_usage(folder).free - args.disk_budget_mib * MIB)
        self.sample_time = 0
        self.limit = args.jobs
        self.paused = threading.Event()

    def low_disk(self):
        if not self.paused.is_set() and shutil.disk_usage(self.folder).free < self.reserve:
            self.paused.set()
        return self.paused.is_set()

    def capacity(self, active):
        if self.low_disk():
            return 0
        if not self.args.adaptive:
            return self.args.jobs
        now = time.monotonic()
        if now - self.sample_time >= 1:
            self.sample_time = now
            cpus = os.cpu_count() or 1
            load = os.getloadavg()[0]
            # Let one task progress on already-busy hosts.
            cpu_limit = max(1, int(cpus - load + active))
            memory = available_memory()
            ram_limit = self.args.jobs
            if memory is not None:
                ram_limit = max(1, active + (memory - 512) // self.args.memory_per_job_mib)
            self.limit = min(self.args.jobs, cpu_limit, ram_limit)
        return self.limit

    def schedule(self, numbers, run, stop):
        # Submit only admitted tasks. Unstarted tasks remain pending in SQLite.
        pending = iter(numbers)
        active = set()
        exhausted = False
        with ThreadPoolExecutor(max_workers=self.args.jobs) as pool:
            while active or not exhausted:
                limit = 0 if stop.is_set() else self.capacity(len(active))
                while len(active) < limit and not exhausted and not stop.is_set():
                    number = next(pending, None)
                    if number is None:
                        exhausted = True
                    else:
                        active.add(pool.submit(run, number))
                if not active:
                    break
                done, active = wait(active, timeout=0.5, return_when=FIRST_COMPLETED)
                for future in done:
                    future.result()


def exited(proc):
    # Leave the leader waitable to reserve its PID until we finish signalling
    # its process group. Older macOS Python builds lack waitid.
    if hasattr(os, "waitid"):
        return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None
    return proc.poll() is not None


def terminate_group(proc):
    if not exited(proc):
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + 3
        while not exited(proc) and time.monotonic() < deadline:
            time.sleep(0.05)
    if proc.returncode is None:
        # Darwin returns EPERM when a waitable zombie is the group's only member.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def execute(work, command, env, policy, stop, timeout, lease_fd, *, governor, on_start=None, interactive=False):
    if stop.is_set():
        return 130
    argv, env = policy.launch(work, command, env)
    deadline = time.monotonic() + timeout if timeout else None
    # Children keep a shared lease on the batch after a supervisor crash.
    with subprocess.Popen(argv, cwd=work, env=env, start_new_session=True,
                          pass_fds=(lease_fd,), stdin=None if interactive else subprocess.DEVNULL) as proc:
        try:
            if on_start:
                on_start(proc.pid)
            next_sample = 0
            while not exited(proc):
                now = time.monotonic()
                if deadline and now >= deadline:
                    return 124
                if now >= next_sample:
                    if governor.low_disk():
                        return 75
                    if policy.memory_mb and policy.memory_exceeded(proc.pid):
                        return 137
                    next_sample = now + 1
                if stop.wait(0.1):
                    return 130
        finally:
            terminate_group(proc)
        return proc.returncode
