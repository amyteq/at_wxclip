/*
 * Copyright (C) 2008 The Android Open Source Project
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *      http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 *
 * Narrow LP64 ABI subset for the isolated Redroid diagnostic wrapper.
 * Derived from Android 13 r1 libhardware bbd07bd2e60752a665ebc9b0915241f3c1636516,
 * system/core 83366e7e7a1556ab6cff117673bb9f17b973de99, and gralloc_priv.h
 * from vendor_redroid 1686c1825c146891d06004e35e7c362b58d3f1bc.
 * Modified for wxclip: only the declarations and layout checks needed by
 * the wrapper are included. See LICENSE-APACHE-2.0 in this directory.
 */
#ifndef WXCLIP_DIAGNOSTIC_GRALLOC_ABI_H
#define WXCLIP_DIAGNOSTIC_GRALLOC_ABI_H

#include <stddef.h>
#include <stdint.h>

#if !defined(__LP64__)
#error "This diagnostic ABI header is restricted to LP64 Android ARM64 and host tests."
#endif

#define HARDWARE_MODULE_TAG 0x48574d54U
#define HARDWARE_DEVICE_TAG 0x48574454U
#define HARDWARE_HAL_API_VERSION 0x0100U
#define GRALLOC_MODULE_API_VERSION_0_1 0x0001U
#define GRALLOC_MODULE_API_VERSION_0_2 0x0002U
#define GRALLOC_HARDWARE_MODULE_ID "gralloc"
#define GRALLOC_HARDWARE_GPU0 "gpu0"
#define HAL_MODULE_INFO_SYM HMI
#define HAL_MODULE_INFO_SYM_AS_STR "HMI"
#define HAL_PIXEL_FORMAT_YV12 0x32315659
#define HAL_PIXEL_FORMAT_YCbCr_420_888 0x23
#define GRALLOC_USAGE_SW_READ_OFTEN 0x00000003U
#define GRALLOC_USAGE_SW_WRITE_OFTEN 0x00000030U
#define STOCK_HANDLE_MAGIC 0x03141592
#define STOCK_HANDLE_NUM_FDS 1
#define STOCK_HANDLE_NUM_INTS 8
#define STOCK_HANDLE_FRAMEBUFFER_FLAG 0x00000001

typedef struct native_handle {
    int version;
    int numFds;
    int numInts;
    int data[0];
} native_handle_t;
typedef const native_handle_t *buffer_handle_t;

struct hw_module_t;
struct hw_device_t;
typedef struct hw_module_methods_t {
    int (*open)(const struct hw_module_t *, const char *, struct hw_device_t **);
} hw_module_methods_t;

typedef struct hw_module_t {
    uint32_t tag;
    uint16_t module_api_version;
    uint16_t hal_api_version;
    const char *id;
    const char *name;
    const char *author;
    hw_module_methods_t *methods;
    void *dso;
    uint64_t reserved[25];
} hw_module_t;

typedef struct hw_device_t {
    uint32_t tag;
    uint32_t version;
    hw_module_t *module;
    uint64_t reserved[12];
    int (*close)(struct hw_device_t *);
} hw_device_t;

struct android_ycbcr {
    void *y;
    void *cb;
    void *cr;
    size_t ystride;
    size_t cstride;
    size_t chroma_step;
    uint32_t reserved[8];
};

typedef struct gralloc_module_t {
    hw_module_t common;
    int (*registerBuffer)(const struct gralloc_module_t *, buffer_handle_t);
    int (*unregisterBuffer)(const struct gralloc_module_t *, buffer_handle_t);
    int (*lock)(const struct gralloc_module_t *, buffer_handle_t, int,
                int, int, int, int, void **);
    int (*unlock)(const struct gralloc_module_t *, buffer_handle_t);
    int (*perform)(const struct gralloc_module_t *, int, ...);
    int (*lock_ycbcr)(const struct gralloc_module_t *, buffer_handle_t, int,
                      int, int, int, int, struct android_ycbcr *);
    int (*lockAsync)(const struct gralloc_module_t *, buffer_handle_t, int,
                     int, int, int, int, void **, int);
    int (*unlockAsync)(const struct gralloc_module_t *, buffer_handle_t, int *);
    int (*lockAsync_ycbcr)(const struct gralloc_module_t *, buffer_handle_t, int,
                           int, int, int, int, struct android_ycbcr *, int);
    int32_t (*getTransportSize)(const struct gralloc_module_t *, buffer_handle_t,
                                uint32_t *, uint32_t *);
    int32_t (*validateBufferSize)(const struct gralloc_module_t *, buffer_handle_t,
                                  uint32_t, uint32_t, int32_t, int, uint32_t);
    void *reserved_proc[1];
} gralloc_module_t;

typedef struct alloc_device_t {
    hw_device_t common;
    int (*alloc)(struct alloc_device_t *, int, int, int, int, buffer_handle_t *, int *);
    int (*free)(struct alloc_device_t *, buffer_handle_t);
    void (*dump)(struct alloc_device_t *, char *, int);
    void *reserved_proc[7];
} alloc_device_t;

/* Exact LP64 native_handle tail from the preserved stock gralloc source. */
typedef struct stock_private_handle_t {
    native_handle_t nativeHandle;
    int fd;
    int magic;
    int flags;
    int size;
    int offset;
    uint64_t base __attribute__((aligned(8)));
    int pid;
} stock_private_handle_t;

/* Boolean validator; it deliberately does not dereference fields past the
 * native header until stock transport counts match. It never mutates handles. */
static inline int stock_handle_valid(buffer_handle_t handle) {
    return handle && handle->version == (int)sizeof(native_handle_t) &&
           handle->numFds == STOCK_HANDLE_NUM_FDS &&
           handle->numInts == STOCK_HANDLE_NUM_INTS &&
           ((const stock_private_handle_t *)handle)->magic == STOCK_HANDLE_MAGIC;
}

_Static_assert(sizeof(void *) == 8, "LP64 pointer ABI");
_Static_assert(sizeof(native_handle_t) == 12, "stock native header ABI");
_Static_assert(sizeof(hw_module_t) == 248, "AOSP13 module ABI");
_Static_assert(offsetof(hw_module_t, methods) == 32, "AOSP13 methods offset");
_Static_assert(sizeof(hw_device_t) == 120, "AOSP13 device ABI");
_Static_assert(offsetof(hw_device_t, close) == 112, "AOSP13 close offset");
_Static_assert(sizeof(gralloc_module_t) == 344, "AOSP13 gralloc0 ABI");
_Static_assert(offsetof(gralloc_module_t, lock_ycbcr) == 288, "AOSP13 ycbcr offset");
_Static_assert(sizeof(alloc_device_t) == 200, "AOSP13 alloc device ABI");
_Static_assert(offsetof(alloc_device_t, alloc) == 120, "AOSP13 alloc offset");
_Static_assert(sizeof(struct android_ycbcr) == 80, "AOSP13 ycbcr result ABI");
_Static_assert(sizeof(stock_private_handle_t) == 48, "stock handle size");
_Static_assert(offsetof(stock_private_handle_t, fd) == 12, "stock fd offset");
_Static_assert(offsetof(stock_private_handle_t, magic) == 16, "stock magic offset");
_Static_assert(offsetof(stock_private_handle_t, size) == 24, "stock size offset");
_Static_assert(offsetof(stock_private_handle_t, offset) == 28, "stock offset offset");
_Static_assert(offsetof(stock_private_handle_t, base) == 32, "stock base offset");
_Static_assert(offsetof(stock_private_handle_t, pid) == 40, "stock pid offset");

#endif
