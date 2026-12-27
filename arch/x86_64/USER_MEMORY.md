# x86_64 user-frame lifecycle (prototype)

This document describes the frame-ownership and mapping primitives used by the
fixed ring-3 probe. The probe now has a separate page-table root. Its root
shares the supervisor-only kernel and usable-RAM mapping below 1 GiB, while
its user leaves are absent from the console's kernel root. This is one fixed
probe, not a general process address-space manager or security boundary
between tasks.
The probe's linked text and data are copied into claimed user frames before
mapping. Their kernel-image source pages remain supervisor-only and NX.

## Frame ownership

`x64_pmm_allocate_page()` returns an allocated, untyped frame and clears its
contents. A caller must claim it as either a page-table frame or a user frame
before using the corresponding mapping API. Those ownership classes cannot
overlap.

Page-table frames can only be released with `x64_pmm_free_page_table()`. User
frames can be mapped at one user virtual address at a time. The PMM records
whether each user frame currently has a mapping, which prevents a second user
alias and prevents freeing the frame while it remains mapped.

## Mapping lifecycle

1. Allocate a frame and claim it with `x64_pmm_claim_user_page()`.
2. Map it with `x64_page_table_map_user_page()`. The mapper accepts only a
   claimed user frame, a page-aligned user address, and W^X permissions.
3. Validate complete user ranges with `x64_page_table_validate_user_range()`
   before the kernel accesses them. `x64_page_table_copy_from_user()` checks
   the complete range, requires mapped PMM-owned user frames, and copies via
   their physical identity mappings into a kernel buffer.
4. Unmap with `x64_page_table_unmap_user_page()`. It invalidates the translation,
   returns the still-owned frame, and releases empty intermediate page-table
   levels.
5. Release the now-unmapped frame with `x64_pmm_free_page()`. Release clears the
   frame before returning it to the free pool.

The mapper rolls back its ownership mark and reclaims empty intermediate tables
if it cannot install a mapping. Mapping and validation operate on the active
root. The console uses the kernel root; the probe root is active during probe
setup, execution, and syscalls. CR3 is restored to the kernel root afterward.
The API is single-CPU and has no locking or reference counts. It does not
manage general processes, shared user pages, ELF segments, or user heaps.

## Validation

The serial command `user-page-test` checks that an owned frame maps with
user-write permission, rejects a second mapping of the same frame, validates
single-page and cross-page ranges, unmaps the frame, reclaims newly created
table levels, and restores allocator counts. The `pmm selftest` command checks
that page contents are cleared both on release and on reuse.
The `user-test` command checks the probe twice, including that the kernel root
cannot validate the probe's user pages after each return.
