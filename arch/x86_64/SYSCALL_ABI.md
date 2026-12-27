# LolOS x86_64 syscall ABI (prototype)

This ABI is an experimental bring-up interface for one fixed ring-3 test
program. It does not define process creation, scheduling, signals, file
descriptors beyond the test console, or a stable application binary interface.
The kernel remains a single-CPU ring-0 prototype.

## Entry and register convention

The CPU's `SYSCALL` instruction loads the kernel code/data selectors from
`IA32_STAR`, saves the user return RIP in `RCX`, saves user flags in `R11`, and
does not switch stacks. The entry stub swaps GS, saves the user stack pointer,
and switches to a dedicated guarded kernel stack before calling C code. TSS
`RSP0` points to that same stack for exceptions from ring 3.

The syscall number and arguments are:

| Register | Meaning |
| --- | --- |
| `RAX` | syscall number |
| `RDI`, `RSI`, `RDX`, `R10`, `R8`, `R9` | arguments 0 through 5 |
| `RAX` on return | result or negative error number |

The current entry preserves all general registers except `RAX`, `RCX`, and
`R11`. `RCX` and `R11` are clobbered by the instruction and return path. User
flags are sanitized before `SYSRET`; IF, TF, DF, IOPL, NT, and AC are not
restored. User mode starts with interrupts disabled. The fixed test does not
enable external interrupts.

## Implemented calls

| Number | Name | Arguments | Result |
| --- | --- | --- | --- |
| 0 | `exit` | `RDI`: status | Returns to the kernel test harness; this is not a general process exit. |
| 1 | `write` | `RDI`: descriptor, `RSI`: user buffer, `RDX`: length | Number of bytes written, or a negative error. Descriptor 1 writes to COM1. |

`write` accepts at most 128 bytes per call. The kernel checks the full address
range for overflow, verifies every covered page is user-readable and backed by
a mapped PMM-owned user frame, then copies through its identity-mapped physical
address into a bounded kernel buffer. It rejects a range crossing into an
unmapped page before copying. Errors are `-EBADF` (-9) for an
unsupported descriptor, `-E2BIG` (-7) for an oversized write, `-EFAULT` (-14)
for an invalid user range, and `-ENOSYS` (-38) for an unknown call. A zero-byte
write to descriptor 1 returns zero without reading the supplied pointer.

## Current user mapping

The built-in probe copies its linked text and data images into separate
PMM-owned pages at `0x40000000` (read-only executable) and `0x40003000`
(read-only NX). Their original kernel-image pages remain supervisor-only and
NX. Its one writable NX stack page is allocated at `0x40002000`; the preceding
page at `0x40001000` is absent as a guard. The probe performs a stack push/pop
and the harness checks the user mappings and the inaccessible kernel-image
sources. Other kernel leaves remain supervisor-only even though the
paging-structure parents covering the probe have the user bit set.
The probe runs under its own page-table root. That root shares the supervisor
mapping below 1 GiB; the console's kernel root has no probe user leaves.
The kernel switches back to its root after the probe exits.
The `exception-test user` console command starts a separate fatal probe that
reads mapped supervisor-only kernel text from ring 3. The expected page fault
has error code `0x5` (present, user read) and reports the kernel text address
in CR2; the handler halts instead of returning to the console.
`exception-test user-ro` attempts to write the read-only probe text and expects
error code `0x7` (present, user write). `exception-test user-nx` writes a byte
to the stack and attempts to execute it; the expected error is `0x15`
(present, user instruction fetch). Both check CR2, ring-3 CS, and the faulting
RIP in the QEMU serial smoke test.

The syscall return path accepts only a RIP inside the copied test text
and an RSP within the fixed stack page. The test exercises stack access, an
unknown syscall, unsupported descriptor, oversized and zero-length writes, an
unmapped pointer, a valid bounded write, and `exit`. No arbitrary ELF or
user-supplied code can be loaded yet. The ABI, memory layout, and syscall
semantics may change as process and address-space support is developed.
