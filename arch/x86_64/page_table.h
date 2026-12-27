#ifndef LOLOS_X86_64_PAGE_TABLE_H
#define LOLOS_X86_64_PAGE_TABLE_H

#include <stdint.h>

struct x64_page_table_stats {
    uint64_t root_physical;
    uint64_t probe_root_physical;
    uint32_t kernel_pages;
    uint32_t usable_pages;
    uint32_t table_pages;
};

/* Build an identity map from the normalized memory map and activate it. */
int x64_page_table_init(void);
void x64_page_table_get_stats(struct x64_page_table_stats *stats);

/* A probe root shares only supervisor kernel mappings below 1 GiB. */
int x64_page_table_create_probe_root(void);
int x64_page_table_activate_probe_root(void);
void x64_page_table_activate_kernel_root(void);
int x64_page_table_destroy_probe_root(void);

/* Map a PMM-owned user page at one virtual address; enforce W^X. */
int x64_page_table_map_user_page(uint64_t virtual_address,
                                uint64_t physical_address,
                                int writable, int executable);

/* Remove a user mapping and return its still-owned frame to the caller. */
int x64_page_table_unmap_user_page(uint64_t virtual_address,
                                  uint64_t *physical_address_out);

/* Validate every page in a user range before the kernel dereferences it. */
int x64_page_table_validate_user_range(uint64_t address, uint64_t length,
                                       int writable);

/* Copy a fully validated range from PMM-owned user frames into kernel memory. */
int x64_page_table_copy_from_user(void *destination, uint64_t address,
                                  uint64_t length);

/* Check PMM ownership, mapping, unmapping, reclamation, and range validation. */
int x64_page_table_user_mapping_self_test(void);

#endif
