#ifndef MINI_STDIO_H
#define MINI_STDIO_H
#include <stddef.h>
#include <stdarg.h>
int printf(const char*,...); int snprintf(char*,size_t,const char*,...);
int vsnprintf(char*,size_t,const char*,va_list); int puts(const char*); int putchar(int);
typedef struct FILE FILE;
FILE *fopen(const char*,const char*); int fclose(FILE*);
#define EOF (-1)
#endif
#define SEEK_SET 0
#define SEEK_END 2
int fseek(FILE*,long,int); long ftell(FILE*); size_t fread(void*,size_t,size_t,FILE*); size_t fwrite(const void*,size_t,size_t,FILE*);
int remove(const char*);
int rename(const char*,const char*);
