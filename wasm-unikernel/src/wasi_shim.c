#include <stdint.h>
#include <stddef.h>
#include "wasm3.h"
#include "m3_env.h"
static inline void o_b(unsigned short p,unsigned char v){__asm__ volatile("outb %0,%1"::"a"(v),"Nd"(p));}
static inline unsigned char i_b(unsigned short p){unsigned char v;__asm__ volatile("inb %1,%0":"=a"(v):"Nd"(p));return v;}
static void sc(char c){while(!(i_b(0x3FD)&0x20));o_b(0x3F8,(unsigned char)c);}
/* wasi_snapshot_preview1.fd_write(fd, iovs, iovs_len, nwritten) -> errno(0) */
m3ApiRawFunction(wasi_fd_write){
    m3ApiGetArg(uint32_t, fd);
    m3ApiGetArgMem(const uint32_t*, iovs);
    m3ApiGetArg(uint32_t, iovs_len);
    m3ApiGetArgMem(uint32_t*, nwritten);
    (void)fd;
    uint8_t* mem = (uint8_t*)_mem;
    uint32_t total=0;
    for(uint32_t i=0;i<iovs_len;i++){
        uint32_t base=iovs[i*2], len=iovs[i*2+1];
        for(uint32_t j=0;j<len;j++) sc((char)mem[base+j]);
        total+=len;
    }
    if(nwritten) *nwritten=total;
    m3ApiReturnType(uint32_t);
    m3ApiReturn(0);
}
