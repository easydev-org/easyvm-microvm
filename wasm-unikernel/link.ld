ENTRY(_start32)
SECTIONS {
  . = 0x100000;          /* 1 MiB load address */
  /* .note.Xen must be among the FIRST program headers: the PVH loader scans it to find the entry
     point. Placing it after .bss padded the file out to the whole .bss gap (~5 MiB). */
  .note.Xen : { *(.note.Xen) }
  .text : { *(.text) }
  .rodata : { *(.rodata*) }
  .data : { *(.data*) }
  .bss : { *(.bss*) *(COMMON) }
}
