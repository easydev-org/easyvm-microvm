#include <stddef.h>
#include <stdint.h>
#include <stdarg.h>
#include <string.h>
#include <stdlib.h>
#include <stdio.h>
#include <errno.h>
int errno;
static inline void o_b(unsigned short p,unsigned char v){__asm__ volatile("outb %0,%1"::"a"(v),"Nd"(p));}
static inline unsigned char i_b(unsigned short p){unsigned char v;__asm__ volatile("inb %1,%0":"=a"(v):"Nd"(p));return v;}
static void sc(char c){while(!(i_b(0x3FD)&0x20));o_b(0x3F8,(unsigned char)c);}
int putchar(int c){sc((char)c);return c;}
int puts(const char*s){while(*s)sc(*s++);sc('\n');return 0;}

/* bump allocator over a static arena */
static unsigned char arena[4*1024*1024]; static size_t ap=0;
void *malloc(size_t n){ n=(n+15)&~15u; if(ap+n>sizeof(arena)){return 0;} void*p=&arena[ap]; ap+=n; return p; }
void *calloc(size_t n,size_t s){ void*p=malloc(n*s); if(p){memset(p,0,n*s);} return p; }
void free(void*p){(void)p;}
void *realloc(void*p,size_t n){ void*q=malloc(n); if(p&&q){memcpy(q,p,n);} return q; }
void exit(int c){(void)c; for(;;){__asm__ volatile("cli;hlt");}}
void abort(void){exit(1);}

void *memcpy(void*d,const void*s,size_t n){unsigned char*dd=d;const unsigned char*ss=s;while(n--)*dd++=*ss++;return d;}
void *memmove(void*d,const void*s,size_t n){unsigned char*dd=d;const unsigned char*ss=s;if(dd<ss){while(n--)*dd++=*ss++;}else{dd+=n;ss+=n;while(n--)*--dd=*--ss;}return d;}
void *memset(void*d,int c,size_t n){unsigned char*dd=d;while(n--)*dd++=(unsigned char)c;return d;}
int memcmp(const void*a,const void*b,size_t n){const unsigned char*x=a,*y=b;while(n--){if(*x!=*y)return *x-*y;x++;y++;}return 0;}
size_t strlen(const char*s){size_t n=0;while(s[n])n++;return n;}
int strcmp(const char*a,const char*b){while(*a&&*a==*b){a++;b++;}return (unsigned char)*a-(unsigned char)*b;}
int strncmp(const char*a,const char*b,size_t n){while(n&&*a&&*a==*b){a++;b++;n--;}return n?(unsigned char)*a-(unsigned char)*b:0;}
char *strcpy(char*d,const char*s){char*r=d;while((*d++=*s++));return r;}
char *strncpy(char*d,const char*s,size_t n){char*r=d;while(n&&(*d++=*s++))n--;while(n--)*d++=0;return r;}
char *strchr(const char*s,int c){for(;*s;s++)if(*s==c)return (char*)s;return c?0:(char*)s;}
int isdigit(int c){return c>='0'&&c<='9';}
int isspace(int c){return c==' '||c=='\t'||c=='\n'||c=='\r'||c=='\f'||c=='\v';}
int isalpha(int c){return (c>='a'&&c<='z')||(c>='A'&&c<='Z');}
int isalnum(int c){return isalpha(c)||isdigit(c);}
int isxdigit(int c){return isdigit(c)||(c>='a'&&c<='f')||(c>='A'&&c<='F');}
int tolower(int c){return (c>='A'&&c<='Z')?c+32:c;}
int toupper(int c){return (c>='a'&&c<='z')?c-32:c;}
int abs(int x){return x<0?-x:x;}
int atoi(const char*s){int v=0;while(isspace(*s))s++;int neg=0;if(*s=='-'){neg=1;s++;}while(isdigit(*s)){v=v*10+(*s-'0');s++;}return neg?-v:v;}
long strtol(const char*s,char**e,int b){long v=0;while(*s>='0'&&*s<='9'){v=v*10+(*s-'0');s++;}if(e)*e=(char*)s;return v;}
long long strtoll(const char*s,char**e,int b){long long v=0;while(*s>='0'&&*s<='9'){v=v*10+(*s-'0');s++;}if(e)*e=(char*)s;return v;}
unsigned long long strtoull(const char*s,char**e,int b){unsigned long long v=0;while(*s>='0'&&*s<='9'){v=v*10+(*s-'0');s++;}if(e)*e=(char*)s;return v;}
double strtod(const char*s,char**e){double v=0;while(*s>='0'&&*s<='9'){v=v*10+(*s-'0');s++;}if(e)*e=(char*)s;return v;}

/* vsnprintf: %d %u %x %s %c %ld %llu %% */
int vsnprintf(char*out,size_t cap,const char*fmt,va_list va){
  char buf[32]; size_t o=0; char*ob=out;
  #define PUT(ch) do{ if(o+1<cap){ob[o]=(ch);} o++; }while(0)
  for(;*fmt;fmt++){
    if(*fmt!='%'){PUT(*fmt);continue;}
    fmt++; int lng=0; while(*fmt=='l'){lng++;fmt++;}
    if(*fmt=='%'){PUT('%');continue;}
    if(*fmt=='s'){char*s=va_arg(va,char*);while(*s)PUT(*s++);continue;}
    if(*fmt=='c'){PUT((char)va_arg(va,int));continue;}
    long long v; int neg=0;
    if(*fmt=='d'||*fmt=='i'){ v = lng>=2?va_arg(va,long long):(long long)va_arg(va,int); if(v<0){neg=1;v=-v;} int i=0; if(!v)buf[i++]='0'; while(v){buf[i++]='0'+v%10;v/=10;} if(neg)PUT('-'); while(i--)PUT(buf[i]); continue; }
    if(*fmt=='u'||*fmt=='x'){ unsigned long long uv= lng>=2?va_arg(va,unsigned long long):(unsigned long long)va_arg(va,unsigned int); const char*h="0123456789abcdef"; int i=0; int base=(*fmt=='x')?16:10; if(!uv)buf[i++]='0'; while(uv){int d=(int)(uv%base); buf[i++]=(base==16)?h[d]:('0'+d); uv/=base;} while(i--)PUT(buf[i]); continue; }
    PUT('%'); PUT(*fmt);
  }
  if(cap){ob[o<cap?o:cap-1]=0;}
  #undef PUT
  return (int)o;
}
int printf(const char*fmt,...){char b[512];va_list va;va_start(va,fmt);int n=vsnprintf(b,sizeof b,fmt,va);va_end(va);for(int i=0;i<n&&b[i];i++)sc(b[i]);return n;}
int snprintf(char*out,size_t c,const char*fmt,...){va_list va;va_start(va,fmt);int n=vsnprintf(out,c,fmt,va);va_end(va);return n;}

/* math stubs (integer-ish; enough for wasm3 compile paths) */
double floor(double x){return (double)(long long)x;}
double ceil(double x){long long i=(long long)x; return (x>0&&x!=(double)i)?(double)(i+1):(double)i;}
double trunc(double x){return (double)(long long)x;}
double rint(double x){return (double)(long long)(x+0.5);}
double nearbyint(double x){return rint(x);}
double sqrt(double x){if(x<=0)return 0;double g=x/2;for(int i=0;i<20;i++)g=(g+x/g)/2;return g;}
double fabs(double x){return x<0?-x:x;}
float fabsf(float x){return x<0?-x:x;}
double fmod(double a,double b){return a-(long long)(a/b)*b;}
double pow(double a,double b){double r=1;for(int i=0;i<(int)b;i++)r*=a;return r;}
double ldexp(double x,int e){while(e-->0)x*=2;while(e++<0)x/=2;return x;}
double frexp(double x,int*e){*e=0;if(x==0)return 0;while(x>=1){x/=2;(*e)++;}while(x<0.5){x*=2;(*e)--;}return x;}
double copysign(double x,double y){return (y<0)?-fabs(x):fabs(x);}
float copysignf(float x,float y){return (y<0)?-fabsf(x):fabsf(x);}
float floorf(float x){return (float)floor(x);}
float ceilf(float x){return (float)ceil(x);}
float truncf(float x){return (float)trunc(x);}
float roundf(float x){return (float)rint(x);}
float rintf(float x){return (float)rint(x);}
float nearbyintf(float x){return (float)rint(x);}
float sqrtf(float x){return (float)sqrt(x);}
float fmodf(float a,float b){return (float)fmod(a,b);}
int isnan(double x){return x!=x;}
int isinf(double x){return !isnan(x)&&x!=0&&(1.0/x)==0;}
int signbit(double x){return x<0;}

/* 64-bit soft division helpers (libgcc normally provides these). Shift-subtract. */
unsigned long long __udivmoddi4(unsigned long long n, unsigned long long d, unsigned long long*rem){
    unsigned long long q=0, r=0;
    if(!d){ if(rem)*rem=0; return 0; }
    for(int i=63;i>=0;i--){ r=(r<<1)|((n>>i)&1ULL); if(r>=d){r-=d;q|=(1ULL<<i);} }
    if(rem)*rem=r; return q;
}
unsigned long long __udivdi3(unsigned long long n,unsigned long long d){return __udivmoddi4(n,d,0);}
unsigned long long __umoddi3(unsigned long long n,unsigned long long d){unsigned long long r;__udivmoddi4(n,d,&r);return r;}
long long __divdi3(long long n,long long d){int s=0;if(n<0){n=-n;s^=1;}if(d<0){d=-d;s^=1;}long long q=(long long)__udivmoddi4(n,d,0);return s?-q:q;}
long long __moddi3(long long n,long long d){int s=0;if(n<0){n=-n;s=1;}if(d<0){d=-d;}long long r=(long long)__udivmoddi4(n,d,0);/*wrong*/ unsigned long long rr;__udivmoddi4(n,d,&rr);r=(long long)rr;return s?-r:r;}

int __popcountdi2(unsigned long long x){int c=0;while(x){c+=x&1;x>>=1;}return c;}
int __popcountsi2(unsigned int x){int c=0;while(x){c+=x&1;x>>=1;}return c;}
int __popcountti2(unsigned long long x){return __popcountdi2(x);}
int remove(const char*p){(void)p;return -1;}

/* file stubs: wasm3 references its file API even though we pass an in-memory buffer */
#include <stdio.h>
FILE *fopen(const char*a,const char*b){(void)a;(void)b;return 0;}
int fclose(FILE*f){(void)f;return -1;}
int fseek(FILE*f,long o,int w){(void)f;(void)o;(void)w;return -1;}
long ftell(FILE*f){(void)f;return -1;}
size_t fread(void*p,size_t a,size_t b,FILE*f){(void)p;(void)a;(void)b;(void)f;return 0;}
size_t fwrite(const void*p,size_t a,size_t b,FILE*f){(void)p;(void)a;(void)b;(void)f;return 0;}
int rename(const char*a,const char*b){(void)a;(void)b;return -1;}
