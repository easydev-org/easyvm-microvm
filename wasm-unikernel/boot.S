    .section .note.Xen, "a"
    .align 4
    .long 4
    .long 4
    .long 18
    .asciz "Xen"
    .align 4
    .long _start32

    .section .text
    .code32
    .global _start32
    .extern kmain
_start32:
    cli
    movl $stack_top, %esp
    call kmain
1:  cli
    hlt
    jmp 1b
    .section .bss
    .align 16
stack:
    .skip 1048576
stack_top:
