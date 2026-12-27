#!/usr/bin/env python3
import argparse
import os
import re
import select
import subprocess
import sys
import time


REGULAR_COMMANDS = [
    ("help", b"Commands:"),
    ("info", b"Memory-map entries retained:"),
    ("paging", b"Runtime page-table root:"),
    ("user-page-test", b"User-page ownership/mapping self-test passed; mapping and page tables reclaimed."),
    ("user-test", b"Ring-3 syscall test passed."),
    ("user-test", b"Ring-3 syscall test passed."),
    ("memmap usable", b"The allocator uses ranges below 1 GiB;"),
    ("pmm", b"Physical page allocator: initialized"),
    ("pmm selftest", b"PMM self-test passed; pages scrubbed on release and reuse."),
    ("pmm", b"Physical page allocator: initialized"),
    ("echo ci-console-ok", b"ci-console-ok"),
    ("halt", b"CPU halted. Reset the VM to continue."),
]

MODULE_COMMANDS = [
    ("info", b"Boot modules reserved: 1"),
    ("modules", b"module[0] base="),
    ("memmap usable", b"The allocator uses ranges below 1 GiB;"),
    ("pmm selftest", b"PMM self-test passed; pages scrubbed on release and reuse."),
    ("halt", b"CPU halted. Reset the VM to continue."),
]

EXCEPTION_COMMANDS = {
    "exception-ud": [
        ("exception-test ud", b"CPU halted after exception."),
    ],
    "exception-pf": [
        ("exception-test pf", b"CPU halted after exception."),
    ],
    "exception-lowmem": [
        ("exception-test lowmem", b"CPU halted after exception."),
    ],
    "exception-guard": [
        ("exception-test guard", b"CPU halted after exception."),
    ],
    "exception-ro": [
        ("exception-test ro", b"CPU halted after exception."),
    ],
    "exception-nx": [
        ("exception-test nx", b"CPU halted after exception."),
    ],
    "exception-module": [
        ("exception-test module", b"CPU halted after exception."),
    ],
    "exception-user": [
        ("exception-test user", b"CPU halted after exception."),
    ],
    "exception-user-ro": [
        ("exception-test user-ro", b"CPU halted after exception."),
    ],
    "exception-user-nx": [
        ("exception-test user-nx", b"CPU halted after exception."),
    ],
}

PAGE_FAULT_EXPECTATIONS = {
    "exception-pf": (b"0x0000000000000002", b"0x0000004000000000"),
    "exception-lowmem": (b"0x0000000000000000", b"0x0000000000080000"),
    "exception-guard": (b"0x0000000000000000", None),
    "exception-ro": (b"0x0000000000000003", None),
    "exception-nx": (b"0x0000000000000011", None),
    "exception-module": (b"0x0000000000000000", None),
    "exception-user": (b"0x0000000000000005", None),
    "exception-user-ro": (b"0x0000000000000007", None),
    "exception-user-nx": (b"0x0000000000000015", None),
}


def wait_for_output(process, output, marker, start, deadline):
    while True:
        position = output.find(marker, start)
        if position >= 0:
            return position + len(marker)
        if process.poll() is not None:
            raise RuntimeError("QEMU exited before producing {!r}".format(marker))

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("timed out waiting for {!r}".format(marker))
        readable, _, _ = select.select([process.stdout], [], [], remaining)
        if not readable:
            raise TimeoutError("timed out waiting for {!r}".format(marker))
        chunk = os.read(process.stdout.fileno(), 4096)
        if not chunk:
            raise RuntimeError("QEMU closed its serial output")
        output.extend(chunk)


def verify_module_pages_are_reserved(output):
    text = output.decode("ascii", errors="replace")
    modules = [
        (int(base, 16), int(length, 16))
        for base, length in re.findall(
            r"module\[\d+\] base=(0x[0-9a-fA-F]+) length=(0x[0-9a-fA-F]+)",
            text,
        )
    ]
    usable = [
        (int(base, 16), int(length, 16))
        for base, length in re.findall(
            r"^\[\d+\] base=(0x[0-9a-fA-F]+) length=(0x[0-9a-fA-F]+)\r?$",
            text,
            re.MULTILINE,
        )
    ]
    if not modules or not usable:
        raise RuntimeError("module or normalized-range output is missing")

    page_mask = 4096 - 1
    for base, length in modules:
        reserved_start = base & ~page_mask
        reserved_end = (base + length + page_mask) & ~page_mask
        for usable_base, usable_length in usable:
            usable_end = usable_base + usable_length
            if reserved_start < usable_end and usable_base < reserved_end:
                raise RuntimeError("a Multiboot module page remains usable")


def verify_allocator_counts(output):
    initial = re.findall(rb"^Free physical pages: (\d+)\r?$", output, re.MULTILINE)
    reports = re.findall(
        rb"Managed pages: (\d+)\r?\nFree pages: (\d+)\r?\nAllocated pages: (\d+)\r?",
        output,
    )
    tables = re.findall(rb"^Page-table pages allocated: (\d+)\r?$", output, re.MULTILINE)
    if len(initial) != 1 or len(reports) != 2 or len(tables) != 1:
        raise RuntimeError("missing or duplicate allocator statistics")
    initial_free = int(initial[0])
    table_pages = int(tables[0])
    for managed_text, free_text, allocated_text in reports:
        managed, free, allocated = map(int, (managed_text, free_text, allocated_text))
        if managed == 0 or free + allocated != managed or allocated < table_pages:
            raise RuntimeError("inconsistent allocator statistics")
        if free != initial_free:
            raise RuntimeError("self-tests changed the free-page count")


def verify_probe_root(output):
    kernel = re.findall(rb"^Runtime page-table root: (0x[0-9a-fA-F]+)\r?$",
                        output, re.MULTILINE)
    probe = re.findall(rb"^Probe page-table root: (0x[0-9a-fA-F]+)\r?$",
                       output, re.MULTILINE)
    if len(kernel) != 1 or len(probe) != 1:
        raise RuntimeError("kernel or probe page-table root is missing")
    kernel_root, probe_root = int(kernel[0], 16), int(probe[0], 16)
    if kernel_root == 0 or probe_root == 0 or kernel_root == probe_root or \
            (kernel_root | probe_root) & 4095:
        raise RuntimeError("probe root is not distinct and page-aligned")


def stop_qemu(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def run_smoke(iso_path, mode, timeout):
    if mode == "regular":
        commands = REGULAR_COMMANDS
    elif mode == "module":
        commands = MODULE_COMMANDS
    else:
        commands = EXCEPTION_COMMANDS[mode]
    debug_path = iso_path + "." + mode + ".qemu-debug.log"
    process = subprocess.Popen(
        [
            "qemu-system-x86_64",
            "-m",
            "128M",
            "-cdrom",
            iso_path,
            "-serial",
            "stdio",
            "-monitor",
            "none",
            "-display",
            "none",
            "-no-reboot",
            "-no-shutdown",
            "-d",
            "int,guest_errors,cpu_reset,in_asm",
            "-D",
            debug_path,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    output = bytearray()
    deadline = time.monotonic() + timeout
    failure = None

    try:
        prompt_end = wait_for_output(process, output, b"lolos> ", 0, deadline)
        cursor = prompt_end
        for command, expected in commands:
            process.stdin.write(command.encode("ascii") + b"\r")
            process.stdin.flush()
            cursor = wait_for_output(process, output, expected, cursor, deadline)
            if command != "halt" and not command.startswith("exception-test "):
                cursor = wait_for_output(process, output, b"lolos> ", cursor, deadline)

        common_required = [
            b"x86_64 exception handlers initialized (IDT/TSS/IST).",
            b"LolOS x86_64: boot handoff received.",
            b"LolOS x86_64: memory map normalized.",
            b"LolOS x86_64: runtime page-table layout active.",
            b"LolOS x86_64: syscall ABI initialized.",
            b"LolOS x86_64: boot map valid.",
        ]
        if mode == "regular":
            required = common_required + [
                b"Boot modules reserved: 0",
                b"Normalized usable page ranges:",
                b"probe user leaves follow W^X.",
                b"Physical page allocator: initialized",
                b"ci-console-ok",
            ]
        elif mode == "module":
            required = common_required + [
                b"Boot modules reserved: 1",
                b"module[0] base=",
            ]
        elif mode == "exception-ud":
            required = common_required + [
                b"invalid opcode (#UD)",
                b"vector=6 error=0x0000000000000000",
                b"RIP=0x",
                b"CPU halted after exception.",
            ]
        elif mode in PAGE_FAULT_EXPECTATIONS:
            expected_error, expected_address = PAGE_FAULT_EXPECTATIONS[mode]
            required = common_required + [
                b"page fault (#PF)",
                b"vector=14 error=" + expected_error,
                b"CPU halted after exception.",
            ]
            user_fault_messages = {
                "exception-user": b"Entering ring 3 to read supervisor-only kernel text.",
                "exception-user-ro": b"Entering ring 3 to write read-only user text.",
                "exception-user-nx": b"Entering ring 3 to execute from the NX user stack.",
            }
            if mode in user_fault_messages:
                required += [user_fault_messages[mode], b"CS=0x0000000000000023"]
        for marker in required:
            if marker not in output:
                raise RuntimeError("expected serial output missing: {!r}".format(marker))

        if mode in PAGE_FAULT_EXPECTATIONS:
            _, expected_address = PAGE_FAULT_EXPECTATIONS[mode]
            if expected_address is None:
                expected_match = re.search(
                    rb"Expected fault address=(0x[0-9a-fA-F]{16})", output
                )
                if not expected_match:
                    raise RuntimeError("expected fault address was not printed")
                expected_address = expected_match.group(1)
            actual_match = re.search(rb"CR2=(0x[0-9a-fA-F]{16})", output)
            if (not actual_match or
                    actual_match.group(1).lower() != expected_address.lower()):
                raise RuntimeError("page-fault CR2 did not match the expected address")
            if mode in ("exception-user", "exception-user-ro", "exception-user-nx"):
                rip_match = re.search(rb"RIP=(0x[0-9a-fA-F]{16})", output)
                rip_start, rip_end = ((0x40002000, 0x40003000)
                                      if mode == "exception-user-nx"
                                      else (0x40000000, 0x40001000))
                if (not rip_match or
                        not rip_start <= int(rip_match.group(1), 16) < rip_end):
                    raise RuntimeError("ring-3 fault RIP is outside expected page")

        if mode == "module":
            verify_module_pages_are_reserved(output)
        if mode == "regular":
            verify_allocator_counts(output)
            verify_probe_root(output)
    except Exception as error:
        failure = error
    finally:
        stop_qemu(process)
        if process.stdin:
            process.stdin.close()
        if process.stdout:
            while select.select([process.stdout], [], [], 0)[0]:
                chunk = os.read(process.stdout.fileno(), 4096)
                if not chunk:
                    break
                output.extend(chunk)
            process.stdout.close()

    if failure is not None:
        sys.stdout.buffer.write(output)
        try:
            with open(debug_path, encoding="utf-8", errors="replace") as debug_file:
                debug_lines = debug_file.readlines()
            sys.stdout.write("\n--- QEMU debug log tail ---\n")
            sys.stdout.writelines(debug_lines[-200:])
        except OSError:
            sys.stdout.write("\nQEMU debug log was not created.\n")
        raise failure

    sys.stdout.buffer.write(output)
    sys.stdout.buffer.write(
        "\nQEMU serial smoke passed ({}).\n".format(mode).encode("ascii")
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("iso")
    parser.add_argument(
        "mode",
        choices=(
            "regular", "module", "exception-ud", "exception-pf",
            "exception-lowmem", "exception-guard", "exception-ro", "exception-nx",
            "exception-module", "exception-user", "exception-user-ro",
            "exception-user-nx",
        ),
    )
    parser.add_argument("--timeout", type=float, default=20.0)
    args = parser.parse_args()

    try:
        run_smoke(args.iso, args.mode, args.timeout)
    except Exception as error:
        print("QEMU serial smoke failed: {}".format(error), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
