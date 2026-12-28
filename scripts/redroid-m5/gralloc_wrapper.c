/*
 * Source-built, isolated Redroid YV12 mapping experiment.
 * Upstream gralloc/handle layout inspected at vendor_redroid
 * 1686c1825c146891d06004e35e7c362b58d3f1bc. Existing RGB allocations and all
 * mappings/ownership remain with the original library; no binary offsets patched.
 */
#include "gralloc_abi.h"
#include "wx_yuv_layout.h"
#include <android/log.h>
#include <dlfcn.h>
#include <errno.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>

#ifndef WX_STOCK_GRALLOC_PATH
#define WX_STOCK_GRALLOC_PATH "/vendor/lib64/hw/gralloc.redroid.stock.so"
#endif
#define LOGE(...) __android_log_print(ANDROID_LOG_ERROR, "WXGralloc", __VA_ARGS__)
#define LOGI(...) __android_log_print(ANDROID_LOG_INFO, "WXGralloc", __VA_ARGS__)

extern gralloc_module_t HMI;
static pthread_once_t stock_once = PTHREAD_ONCE_INIT;
static void *stock_dso;
static gralloc_module_t *stock;
static int stock_status = -ENODEV;

struct wrapped_alloc_device {
    alloc_device_t public_device;
    alloc_device_t *stock_device;
};

static void initialize_stock(void) {
    stock_dso = dlopen(WX_STOCK_GRALLOC_PATH, RTLD_NOW | RTLD_LOCAL);
    if (!stock_dso) { LOGE("stock dlopen failed: %s", dlerror()); return; }
    stock = (gralloc_module_t *)dlsym(stock_dso, HAL_MODULE_INFO_SYM_AS_STR);
    if (!stock || stock == &HMI || stock->common.tag != HARDWARE_MODULE_TAG ||
            stock->common.module_api_version != GRALLOC_MODULE_API_VERSION_0_1 ||
            !stock->common.id || strcmp(stock->common.id, GRALLOC_HARDWARE_MODULE_ID) ||
            !stock->common.methods || !stock->common.methods->open ||
            !stock->registerBuffer || !stock->unregisterBuffer || !stock->lock || !stock->unlock ||
            stock->lock_ycbcr || stock->perform || stock->lockAsync || stock->unlockAsync ||
            stock->lockAsync_ycbcr || stock->getTransportSize || stock->validateBufferSize) {
        LOGE("stock module differs from audited gralloc0.1 shape; refusing repair");
        stock = NULL;
        return;
    }
    HMI.common.hal_api_version = stock->common.hal_api_version;
    stock_status = 0;
    LOGI("loaded audited stock gralloc0.1; wrapper gralloc0.2; handle48/1fd/8ints");
    /* Keep this DSO loaded: callback and device pointers are owned by it. */
}

static int ready(void) {
    int error = pthread_once(&stock_once, initialize_stock);
    return error ? -error : stock_status;
}

/* Current scoped image uses memfd. Require a real fd capacity before footer access.
 * Stock ashmem devices with st_size=0 are deliberately unsupported by this guard.
 */
static int footer_capacity(buffer_handle_t handle, size_t *capacity) {
    if (!stock_handle_valid(handle)) return -EINVAL;
    const stock_private_handle_t *h = (const stock_private_handle_t *)handle;
    if (h->fd < 0 || h->offset != 0 || (h->flags & STOCK_HANDLE_FRAMEBUFFER_FLAG) ||
            h->size < (int)sizeof(struct wx_yuv_footer)) return -EINVAL;
    struct stat info;
    if (fstat(h->fd, &info) != 0) return -errno;
    if (info.st_size < h->size) return -EINVAL;
    *capacity = (size_t)h->size;
    return 0;
}

static int read_footer(buffer_handle_t handle, void *base, struct wx_yuv_footer *footer) {
    if (!base || !footer) return -EINVAL;
    size_t capacity;
    int error = footer_capacity(handle, &capacity);
    if (error) return error;
    memcpy(footer, (const unsigned char *)base + capacity - sizeof(*footer), sizeof(*footer));
    return wx_yuv_footer_validate(footer, capacity);
}

static int wrapper_register(const gralloc_module_t *module, buffer_handle_t handle) {
    (void)module;
    int error = ready();
    if (error) return error;
    return stock->registerBuffer(stock, handle);
}

static int wrapper_unregister(const gralloc_module_t *module, buffer_handle_t handle) {
    (void)module;
    int error = ready();
    if (error) return error;
    return stock->unregisterBuffer(stock, handle);
}

static int wrapper_lock(const gralloc_module_t *module, buffer_handle_t handle, int usage,
        int l, int t, int w, int h, void **address) {
    (void)module;
    int error = ready();
    if (error) return error;
    if (!address) return -EINVAL;
    error = stock->lock(stock, handle, usage, l, t, w, h, address);
    if (error) return error;
    struct wx_yuv_footer footer;
    /* Flexible YUV must be accessed through lock_ycbcr; ordinary RGB/YV12 lock
     * keeps the stock return value. Inspecting padding does not modify pixels.
     */
    if (read_footer(handle, *address, &footer) == 0 && footer.format == WX_FORMAT_YCBCR_420_888) {
        stock->unlock(stock, handle);
        *address = NULL;
        return -EINVAL;
    }
    return 0;
}

static int wrapper_unlock(const gralloc_module_t *module, buffer_handle_t handle) {
    (void)module;
    int error = ready();
    if (error) return error;
    return stock->unlock(stock, handle);
}

static int wrapper_lock_ycbcr(const gralloc_module_t *module, buffer_handle_t handle,
        int usage, int l, int t, int w, int h, struct android_ycbcr *out) {
    (void)module;
    if (!out) return -EINVAL;
    memset(out, 0, sizeof(*out));
    int error = ready();
    if (error) return error;
    size_t capacity;
    error = footer_capacity(handle, &capacity);
    if (error) return error;
    (void)capacity;
    void *base = NULL;
    error = stock->lock(stock, handle, usage, l, t, w, h, &base);
    if (error) return error;
    struct wx_yuv_footer footer;
    error = read_footer(handle, base, &footer);
    if (!error && (l < 0 || t < 0 || w < 0 || h < 0 ||
            (uint32_t)l > footer.width || (uint32_t)t > footer.height ||
            (uint32_t)w > footer.width - (uint32_t)l ||
            (uint32_t)h > footer.height - (uint32_t)t)) error = -EINVAL;
    if (error) {
        stock->unlock(stock, handle);
        return error;
    }
    /* Pointers describe full planes; the lock rectangle only bounds intended access.
     * YV12's in-memory order is Y, V, U. cb means U and cr means V.
     */
    out->y = base;
    out->cr = (unsigned char *)base + (size_t)footer.y_bytes;
    out->cb = (unsigned char *)out->cr + (size_t)footer.c_bytes;
    out->ystride = footer.y_stride;
    out->cstride = footer.c_stride;
    out->chroma_step = 1;
    return 0;
}

static int wrapper_alloc(alloc_device_t *device, int width, int height, int format,
        int usage, buffer_handle_t *out_handle, int *out_stride) {
    struct wrapped_alloc_device *wrapped = (struct wrapped_alloc_device *)device;
    alloc_device_t *original_device = wrapped->stock_device;
    if (format != HAL_PIXEL_FORMAT_YV12 && format != HAL_PIXEL_FORMAT_YCbCr_420_888)
        return original_device->alloc(original_device, width, height, format, usage, out_handle, out_stride);
    if (!out_handle || !out_stride || width <= 0 || height <= 0) return -EINVAL;
    *out_handle = NULL;
    *out_stride = 0;
    struct wx_yuv_layout layout;
    int error = wx_yuv_layout_make((uint32_t)width, (uint32_t)height, (uint32_t)format, &layout);
    if (error) return error;
    buffer_handle_t handle = NULL;
    int stock_stride = 0;
    /* Actual requested YV12 stays YV12 in the stock allocator. Flexible420 is
     * represented by the same valid planar layout and declared by our footer.
     * Stock handles carry no format/dimensions, so their transport ABI is unchanged.
     */
    error = original_device->alloc(original_device, layout.stock_width, layout.stock_height,
            HAL_PIXEL_FORMAT_YV12, usage, &handle, &stock_stride);
    if (error) return error;
    size_t capacity;
    error = footer_capacity(handle, &capacity);
    if (!error && stock_stride != layout.stock_width) error = -EINVAL;
    void *base = NULL;
    int locked = 0;
    if (!error) {
        layout.footer.allocation_bytes = capacity;
        error = wx_yuv_footer_validate(&layout.footer, capacity);
    }
    if (!error) {
        error = stock->lock(stock, handle, GRALLOC_USAGE_SW_WRITE_OFTEN,
                0, 0, width, height, &base);
        locked = !error;
        if (!error && !base) error = -EINVAL;
    }
    if (!error) {
        memcpy((unsigned char *)base + capacity - sizeof(layout.footer), &layout.footer, sizeof(layout.footer));
    }
    if (locked) {
        int unlock_error = stock->unlock(stock, handle);
        if (!error) error = unlock_error;
    }
    if (error) {
        original_device->free(original_device, handle);
        LOGE("YUV allocation rejected width=%d height=%d error=%d", width, height, error);
        return error;
    }
    *out_handle = handle;
    *out_stride = format == HAL_PIXEL_FORMAT_YCbCr_420_888 ? 0 : (int)layout.footer.y_stride;
    LOGI("YUV %dx%d format=%x ystride=%u cstride=%u payload=%llu capacity=%zu",
            width, height, format, layout.footer.y_stride, layout.footer.c_stride,
            (unsigned long long)layout.footer.payload_bytes, capacity);
    return 0;
}

static int wrapper_free(alloc_device_t *device, buffer_handle_t handle) {
    struct wrapped_alloc_device *wrapped = (struct wrapped_alloc_device *)device;
    return wrapped->stock_device->free(wrapped->stock_device, handle);
}

static void wrapper_dump(alloc_device_t *device, char *buffer, int length) {
    struct wrapped_alloc_device *wrapped = (struct wrapped_alloc_device *)device;
    if (wrapped->stock_device->dump) wrapped->stock_device->dump(wrapped->stock_device, buffer, length);
}

static int wrapper_close(hw_device_t *device) {
    struct wrapped_alloc_device *wrapped = (struct wrapped_alloc_device *)device;
    int error = wrapped->stock_device->common.close(&wrapped->stock_device->common);
    free(wrapped);
    return error;
}

static int wrapper_open(const hw_module_t *module, const char *name, hw_device_t **out) {
    (void)module;
    if (!name || !out) return -EINVAL;
    int error = ready();
    if (error) return error;
    if (strcmp(name, GRALLOC_HARDWARE_GPU0)) return stock->common.methods->open(&stock->common, name, out);
    hw_device_t *original = NULL;
    error = stock->common.methods->open(&stock->common, name, &original);
    if (error) return error;
    alloc_device_t *original_device = (alloc_device_t *)original;
    if (!original || original->tag != HARDWARE_DEVICE_TAG || original->module != &stock->common ||
            !original->close || !original_device->alloc || !original_device->free) {
        if (original && original->close) original->close(original);
        return -EINVAL;
    }
    struct wrapped_alloc_device *wrapped = calloc(1, sizeof(*wrapped));
    if (!wrapped) { original->close(original); return -ENOMEM; }
    wrapped->stock_device = original_device;
    wrapped->public_device.common = *original;
    wrapped->public_device.common.module = &HMI.common;
    wrapped->public_device.common.close = wrapper_close;
    wrapped->public_device.alloc = wrapper_alloc;
    wrapped->public_device.free = wrapper_free;
    wrapped->public_device.dump = original_device->dump ? wrapper_dump : NULL;
    *out = &wrapped->public_device.common;
    return 0;
}

static hw_module_methods_t wrapper_methods = { .open = wrapper_open };
__attribute__((visibility("default"))) gralloc_module_t HMI = {
    .common = {
        .tag = HARDWARE_MODULE_TAG,
        .module_api_version = GRALLOC_MODULE_API_VERSION_0_2,
        .hal_api_version = 0,
        .id = GRALLOC_HARDWARE_MODULE_ID,
        .name = "Redroid isolated YV12 layout wrapper",
        .author = "WXClip diagnostic experiment",
        .methods = &wrapper_methods,
    },
    .registerBuffer = wrapper_register,
    .unregisterBuffer = wrapper_unregister,
    .lock = wrapper_lock,
    .unlock = wrapper_unlock,
    .lock_ycbcr = wrapper_lock_ycbcr,
};
