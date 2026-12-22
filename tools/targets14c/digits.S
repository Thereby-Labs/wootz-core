/* C ABI: uint64_t count(const uint8_t *input, size_t length).
   Valid buffers only. No overread is allowed, even with zero length. */
.text
.global hand_digits
#if defined(__x86_64__)
hand_digits:
    xor %eax,%eax
    test %rsi,%rsi
    je 2f
1:  movzbl (%rdi),%ecx
    sub $48,%ecx
    cmp $10,%ecx
    adc $0,%rax
    inc %rdi
    dec %rsi
    jne 1b
2:  ret
#elif defined(__aarch64__)
hand_digits:
    mov x2,0
    cbz x1,2f
1:  ldrb w3,[x0],1
    sub w3,w3,48
    cmp w3,10
    cinc x2,x2,lo
    subs x1,x1,1
    b.ne 1b
2:  mov x0,x2
    ret
#elif defined(__arm__) && __ARM_ARCH >= 7 && !defined(__ARMEB__)
.syntax unified
.arm
.type hand_digits, %function
hand_digits:
    mov r2,#0
    cmp r1,#0
    beq 2f
1:  ldrb r3,[r0],#1
    sub r3,r3,#48
    cmp r3,#10
    addlo r2,r2,#1
    subs r1,r1,#1
    bne 1b
2:  mov r0,r2
    mov r1,#0
    bx lr
#elif defined(__riscv) && __riscv_xlen == 64
hand_digits:
    li a2,0
    beqz a1,2f
1:  lbu a3,0(a0)
    addi a3,a3,-48
    sltiu a3,a3,10
    add a2,a2,a3
    addi a0,a0,1
    addi a1,a1,-1
    bnez a1,1b
2:  mv a0,a2
    ret
#else
#error "unsupported CPU"
#endif
.section .note.GNU-stack,"",%progbits
