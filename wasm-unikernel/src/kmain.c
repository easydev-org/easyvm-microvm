/* kmain for the wasm3 baremetal unikernel.
 * `wasm_module.h` is GENERATED at build time from the .wasm this leg runs; it defines
 * `wasm_bytes[]` / `wasm_len` and `WASM_EXPORT` (the function to call) and `WASM_EXPECT`
 * (the i32 it should return). This file just drives wasm3: parse -> load -> link wasi fd_write
 * -> call the export -> print the result over the serial port.
 */
#include <stdint.h>
#include <stddef.h>
#include "wasm3.h"
#include "m3_env.h"
#include "wasm_module.h"

m3ApiRawFunction(wasi_fd_write);

int kmain(void){
    printf("WASM3-BAREMETAL: wasm3 engine on a unikernel\n");
    IM3Environment env = m3_NewEnvironment();
    if (!env) { printf("env fail\n"); return 1; }
    IM3Runtime rt = m3_NewRuntime(env, 512*1024, NULL);
    if (!rt) { printf("runtime fail\n"); return 1; }
    IM3Module m = NULL;
    M3Result r = m3_ParseModule(env, &m, wasm_bytes, wasm_len);
    if (r) { printf("parse: %s\n", r); return 1; }
    r = m3_LoadModule(rt, m);
    if (r) { printf("load: %s\n", r); return 1; }
    m3_LinkRawFunction(m, "wasi_snapshot_preview1", "fd_write", "i(iiii)", &wasi_fd_write);
    IM3Function f;
    r = m3_FindFunction(&f, rt, WASM_EXPORT);
    if (r) { printf("find(%s): %s\n", WASM_EXPORT, r); return 1; }
    r = m3_CallV(f);
    if (r) { printf("call: %s\n", r); return 1; }
    uint32_t out = 0;
    m3_GetResultsV(f, &out);
    printf("%s() via wasm3 = %u\n", WASM_EXPORT, (unsigned)out);
    if ((int)out == WASM_EXPECT) printf("WASM3-OK\n"); else printf("WASM3-BAD\n");
    return 0;
}
