ENTRY(_start32)
SECTIONS {
  . = 0x100000;          /* 1 MiB load address */
  .text : { *(.text) }
  .rodata : { *(.rodata*) }
  .data : { *(.data*) }
  .bss : { *(.bss*) *(COMMON) }
  .note.Xen : { *(.note.Xen) }
}
