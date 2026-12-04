#ifndef MINI_MATH_H
#define MINI_MATH_H
double floor(double); double ceil(double); double sqrt(double); double fabs(double);
double fmod(double,double); double pow(double,double); double ldexp(double,int);
double frexp(double,int*); double trunc(double); double round(double); double copysign(double,double);
float floorf(float); float sqrtf(float); double rint(double); double nearbyint(double); float fabsf(float); float truncf(float);
int isnan(double); int isinf(double); int signbit(double);
#endif
float copysignf(float,float);
float ceilf(float); float roundf(float); float fmodf(float,float);
float rintf(float); float nearbyintf(float); float sqrtf(float); double rint(double); double nearbyint(double);
#define NAN (0.0f/0.0f)
#define INFINITY (1.0f/0.0f)
