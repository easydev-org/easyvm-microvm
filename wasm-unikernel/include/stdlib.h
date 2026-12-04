#ifndef MINI_STDLIB_H
#define MINI_STDLIB_H
#include <stddef.h>
#include <stdint.h>
void *malloc(size_t); void *calloc(size_t,size_t); void *realloc(void*,size_t); void free(void*);
void exit(int); int atoi(const char*); long strtol(const char*,char**,int);
int abs(int); void abort(void);
#endif
long long strtoll(const char*,char**,int);
unsigned long long strtoull(const char*,char**,int);
double strtod(const char*,char**);
unsigned long strtoul(const char*,char**,int);
