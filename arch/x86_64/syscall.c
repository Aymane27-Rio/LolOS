#include <stddef.h>
#include <stdint.h>

#include "page_table.h"
#include "pmm.h"
#include "serial.h"
#include "syscall.h"
#include "syscall_abi.h"

#define X64_MSR_EFER 0xC0000080u
#define X64_MSR_STAR 0xC0000081u
#define X64_MSR_LSTAR 0xC0000082u
#define X64_MSR_FMASK 0xC0000084u
#define X64_MSR_GS_BASE 0xC0000101u
#define X64_MSR_KERNEL_GS_BASE 0xC0000102u
#define X64_EFER_SCE 0x0000000000000001ULL
#define X64_SYSCALL_FMASK 0x0000000000047700ULL
#define X64_SYSCALL_KERNEL_CS 0x08u
#define X64_SYSRET_USER_BASE 0x10u

struct x64_syscall_cpu_local {
    uint64_t kernel_rsp;
    uint64_t user_rsp;
    uint64_t kernel_resume_rsp;
    uint64_t user_exit_status;
    uint64_t user_write_seen;
};

_Static_assert(offsetof(struct x64_syscall_cpu_local, kernel_rsp) == 0u,
               "syscall assembly kernel RSP offset mismatch");
_Static_assert(offsetof(struct x64_syscall_cpu_local, user_rsp) == 8u,
               "syscall assembly user RSP offset mismatch");
_Static_assert(offsetof(struct x64_syscall_cpu_local, kernel_resume_rsp) == 16u,
               "syscall assembly resume RSP offset mismatch");
_Static_assert(offsetof(struct x64_syscall_frame, user_rflags) == 120u,
               "syscall assembly frame layout mismatch");
_Static_assert(sizeof(struct x64_syscall_frame) == 128u,
               "syscall assembly frame size mismatch");

extern unsigned char __x64_syscall_stack_top[];
extern unsigned char __kernel_text_start[];
extern unsigned char __x64_user_test_text_start[];
extern unsigned char __x64_user_test_text_end[];
extern unsigned char __x64_user_test_rodata_start[];
extern unsigned char __x64_user_test_rodata_end[];
extern void x64_syscall_entry(void);
extern void x64_user_supervisor_fault_entry(void);
extern void x64_user_text_write_fault_entry(void);
extern void x64_user_stack_exec_fault_entry(void);
extern void x64_enter_user(uint64_t user_rip, uint64_t user_rsp);

static struct x64_syscall_cpu_local syscall_cpu_local
    __attribute__((aligned(16)));

static void write_msr(uint32_t msr, uint64_t value)
{
    uint32_t low = (uint32_t)value;
    uint32_t high = (uint32_t)(value >> 32);

    __asm__ volatile ("wrmsr" : : "c"(msr), "a"(low), "d"(high) : "memory");
}

static uint64_t read_msr(uint32_t msr)
{
    uint32_t low;
    uint32_t high;

    __asm__ volatile ("rdmsr" : "=a"(low), "=d"(high) : "c"(msr));
    return ((uint64_t)high << 32) | low;
}

static int map_probe_page(uint64_t virtual_address,
                          const unsigned char *image_start,
                          const unsigned char *image_end, int executable)
{
    uint64_t physical;
    uint64_t size;
    uint64_t index;
    uint8_t *page;

    if ((uintptr_t)image_end <= (uintptr_t)image_start) {
        return 0;
    }
    size = (uint64_t)((uintptr_t)image_end - (uintptr_t)image_start);
    if (size > X64_PMM_PAGE_SIZE) {
        return 0;
    }
    physical = x64_pmm_allocate_page();
    if (physical == 0u) {
        return 0;
    }
    if (!x64_pmm_claim_user_page(physical)) {
        (void)x64_pmm_free_page(physical);
        return 0;
    }
    page = (uint8_t *)(uintptr_t)physical;
    for (index = 0u; index < size; index++) {
        page[index] = image_start[index];
    }
    if (!x64_page_table_map_user_page(virtual_address, physical,
                                      0, executable)) {
        (void)x64_pmm_free_page(physical);
        return 0;
    }
    return 1;
}

static void release_probe_page(uint64_t virtual_address)
{
    uint64_t physical;

    if (x64_page_table_unmap_user_page(virtual_address, &physical)) {
        (void)x64_pmm_free_page(physical);
    }
}

int x64_syscall_init(void)
{
    uint64_t stack_physical;
    uint64_t star;
    uint64_t efer;

    if (!x64_page_table_create_probe_root()) {
        return 0;
    }
    if (!x64_page_table_activate_probe_root()) {
        (void)x64_page_table_destroy_probe_root();
        return 0;
    }
    if (!map_probe_page(X64_USER_TEST_TEXT_PAGE,
                        __x64_user_test_text_start,
                        __x64_user_test_text_end, 1)) {
        goto release_root;
    }
    if (!map_probe_page(X64_USER_TEST_DATA_PAGE,
                        __x64_user_test_rodata_start,
                        __x64_user_test_rodata_end, 0)) {
        release_probe_page(X64_USER_TEST_TEXT_PAGE);
        goto release_root;
    }
    stack_physical = x64_pmm_allocate_page();
    if (stack_physical == 0u) {
        goto release_images;
    }
    if (!x64_pmm_claim_user_page(stack_physical)) {
        (void)x64_pmm_free_page(stack_physical);
        goto release_images;
    }
    if (!x64_page_table_map_user_page(X64_USER_STACK_PAGE,
                                      stack_physical, 1, 0)) {
        (void)x64_pmm_free_page(stack_physical);
        goto release_images;
    }

    syscall_cpu_local.kernel_rsp =
        (uint64_t)(uintptr_t)__x64_syscall_stack_top;
    syscall_cpu_local.user_rsp = 0u;
    syscall_cpu_local.kernel_resume_rsp = 0u;
    syscall_cpu_local.user_exit_status = UINT64_MAX;
    syscall_cpu_local.user_write_seen = 0u;

    write_msr(X64_MSR_GS_BASE,
              (uint64_t)(uintptr_t)&syscall_cpu_local);
    write_msr(X64_MSR_KERNEL_GS_BASE, 0u);

    /* SYSCALL enters with CS=0x08/SS=0x10; SYSRET uses CS=0x23/SS=0x1B. */
    star = ((uint64_t)X64_SYSRET_USER_BASE << 48) |
           ((uint64_t)X64_SYSCALL_KERNEL_CS << 32);
    write_msr(X64_MSR_STAR, star);
    write_msr(X64_MSR_LSTAR, (uint64_t)(uintptr_t)x64_syscall_entry);
    write_msr(X64_MSR_FMASK, X64_SYSCALL_FMASK);

    efer = read_msr(X64_MSR_EFER);
    write_msr(X64_MSR_EFER, efer | X64_EFER_SCE);
    x64_page_table_activate_kernel_root();
    return 1;

release_images:
    release_probe_page(X64_USER_TEST_DATA_PAGE);
    release_probe_page(X64_USER_TEST_TEXT_PAGE);
release_root:
    x64_page_table_activate_kernel_root();
    (void)x64_page_table_destroy_probe_root();
    return 0;
}

static void halt_invalid_user_return(void) __attribute__((noreturn));

static void halt_invalid_user_return(void)
{
    serial_write("Syscall rejected invalid user return state; halting.\n");
    for (;;) {
        __asm__ volatile ("cli; hlt");
    }
}

static void validate_syscall_return(const struct x64_syscall_frame *frame)
{
    uint64_t code_start = X64_USER_TEST_TEXT_PAGE;
    uint64_t code_end = code_start + (uint64_t)(
        (uintptr_t)__x64_user_test_text_end -
        (uintptr_t)__x64_user_test_text_start);

    if (frame->user_rip < code_start || frame->user_rip >= code_end ||
        frame->user_rsp <= X64_USER_STACK_GUARD ||
        frame->user_rsp > X64_USER_STACK_TOP ||
        !x64_page_table_validate_user_range(frame->user_rsp - 1u, 1u, 1)) {
        halt_invalid_user_return();
    }
}

static int64_t syscall_write(uint64_t descriptor, uint64_t user_buffer,
                             uint64_t length)
{
    char kernel_buffer[X64_SYSCALL_MAX_WRITE];
    uint64_t index;

    if (descriptor != 1u) {
        return -X64_SYSCALL_ERRNO_EBADF;
    }
    if (length > X64_SYSCALL_MAX_WRITE) {
        return -X64_SYSCALL_ERRNO_E2BIG;
    }
    if (length == 0u) {
        return 0;
    }
    if (!x64_page_table_copy_from_user(kernel_buffer, user_buffer, length)) {
        return -X64_SYSCALL_ERRNO_EFAULT;
    }
    for (index = 0u; index < length; index++) {
        serial_write_char(kernel_buffer[index]);
    }
    syscall_cpu_local.user_write_seen = 1u;
    return (int64_t)length;
}

uint64_t x64_syscall_dispatch(struct x64_syscall_frame *frame)
{
    uint64_t number;

    validate_syscall_return(frame);
    number = frame->rax;
    switch (number) {
    case X64_SYSCALL_EXIT:
        syscall_cpu_local.user_exit_status = frame->rdi;
        serial_write("Ring-3 syscall exit status=");
        serial_write_u32((uint32_t)frame->rdi);
        serial_write("\n");
        return X64_SYSCALL_EXIT_SENTINEL;
    case X64_SYSCALL_WRITE:
        return (uint64_t)syscall_write(frame->rdi, frame->rsi, frame->rdx);
    default:
        return (uint64_t)-X64_SYSCALL_ERRNO_ENOSYS;
    }
}

int x64_user_test_run(void)
{
    char cross_page[2];
    int passed;

    if (!x64_page_table_activate_probe_root()) {
        return 0;
    }
    syscall_cpu_local.user_exit_status = UINT64_MAX;
    syscall_cpu_local.user_write_seen = 0u;
    x64_enter_user(X64_USER_TEST_TEXT_PAGE,
                   X64_USER_STACK_TOP);
    passed = syscall_cpu_local.user_exit_status == 42u &&
           syscall_cpu_local.user_write_seen != 0u &&
           x64_page_table_copy_from_user(cross_page,
                                         X64_USER_STACK_TOP - 1u, 2u) &&
           cross_page[1] == (char)__x64_user_test_rodata_start[0] &&
           !x64_page_table_validate_user_range(
               (uint64_t)(uintptr_t)__x64_user_test_text_start, 1u, 0) &&
           !x64_page_table_validate_user_range(
               (uint64_t)(uintptr_t)__x64_user_test_rodata_start, 1u, 0) &&
           x64_page_table_validate_user_range(X64_USER_TEST_TEXT_PAGE, 1u, 0) &&
           x64_page_table_validate_user_range(X64_USER_TEST_DATA_PAGE, 1u, 0) &&
           x64_page_table_validate_user_range(X64_USER_STACK_PAGE, 1u, 1) &&
           !x64_page_table_validate_user_range(X64_USER_STACK_GUARD, 1u, 1);
    x64_page_table_activate_kernel_root();
    return passed &&
           !x64_page_table_validate_user_range(X64_USER_TEST_TEXT_PAGE, 1u, 0) &&
           !x64_page_table_validate_user_range(X64_USER_TEST_DATA_PAGE, 1u, 0) &&
           !x64_page_table_validate_user_range(X64_USER_STACK_PAGE, 1u, 0);
}

static int run_user_fault(void (*entry_point)(void), uint64_t fault_address,
                          const char *description)
{
    uint64_t entry = (uint64_t)(uintptr_t)entry_point;
    uint64_t text_start = (uint64_t)(uintptr_t)__x64_user_test_text_start;
    uint64_t text_end = (uint64_t)(uintptr_t)__x64_user_test_text_end;

    if (entry < text_start || entry >= text_end) {
        return 0;
    }
    serial_write("Expected fault address=");
    serial_write_hex64(fault_address);
    serial_write("\n");
    serial_write(description);
    serial_write("\n");
    if (!x64_page_table_activate_probe_root()) {
        return 0;
    }
    x64_enter_user(X64_USER_TEST_TEXT_PAGE + entry - text_start,
                   X64_USER_STACK_TOP);
    x64_page_table_activate_kernel_root();
    return 0;
}

int x64_user_supervisor_fault_run(void)
{
    return run_user_fault(x64_user_supervisor_fault_entry,
                          (uint64_t)(uintptr_t)__kernel_text_start,
                          "Entering ring 3 to read supervisor-only kernel text.");
}

int x64_user_text_write_fault_run(void)
{
    return run_user_fault(x64_user_text_write_fault_entry,
                          X64_USER_TEST_TEXT_PAGE,
                          "Entering ring 3 to write read-only user text.");
}

int x64_user_stack_exec_fault_run(void)
{
    return run_user_fault(x64_user_stack_exec_fault_entry,
                          X64_USER_STACK_TOP - 8u,
                          "Entering ring 3 to execute from the NX user stack.");
}
