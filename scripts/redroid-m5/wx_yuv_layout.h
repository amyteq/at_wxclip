/* Isolated Redroid diagnostic repair. No platform or native_handle ABI changes. */
#ifndef WX_YUV_LAYOUT_H
#define WX_YUV_LAYOUT_H
#include <errno.h>
#include <limits.h>
#include <stdint.h>
#include <string.h>
#define WX_FORMAT_YV12 UINT32_C(0x32315659)
#define WX_FORMAT_YCBCR_420_888 UINT32_C(0x23)
#define WX_LAYOUT_MAGIC0 UINT32_C(0x57585052)
#define WX_LAYOUT_MAGIC1 UINT32_C(0x59555631)

/* Shared-fd footer in extra capacity, never visible pixels or added handle ints. */
struct wx_yuv_footer {
    uint32_t magic0, magic1, version, format;
    uint32_t width, height, y_stride, c_stride;
    uint64_t y_bytes, c_bytes, payload_bytes, allocation_bytes;
};
_Static_assert(sizeof(struct wx_yuv_footer) == 64, "Unexpected footer layout");
struct wx_yuv_layout {
    struct wx_yuv_footer footer;
    int stock_width;
    int stock_height;
};

/* YV12: even dimensions, 16-aligned Y and chroma strides. Stock YV12 allocation
 * uses 2 bytes/pixel; retain at least original height and reserve a footer.
 * Protect its +4, round4096, and signed native_handle.size from overflow.
 */
static inline int wx_yuv_layout_make(uint32_t width, uint32_t height,
        uint32_t format, struct wx_yuv_layout *out) {
    if (!out || !width || !height || (width & 1) || (height & 1) ||
            (format != WX_FORMAT_YV12 && format != WX_FORMAT_YCBCR_420_888)) return -EINVAL;
    uint64_t y_stride = ((uint64_t)width + 15u) & ~UINT64_C(15);
    uint64_t c_stride = ((y_stride / 2u) + 15u) & ~UINT64_C(15);
    uint64_t y_bytes = y_stride * height;
    uint64_t c_bytes = c_stride * (height / 2u);
    const uint64_t cap = (uint64_t)INT_MAX - 4096u;
    if (y_stride > INT_MAX || y_bytes > cap || c_bytes > cap ||
            c_bytes > (cap - y_bytes) / 2u) return -EOVERFLOW;
    uint64_t payload = y_bytes + 2u * c_bytes;
    if (payload > cap - sizeof(struct wx_yuv_footer)) return -EOVERFLOW;
    uint64_t needed = payload + sizeof(struct wx_yuv_footer);
    uint64_t row_bytes = y_stride * 2u;
    uint64_t stock_height = (needed + row_bytes - 1u) / row_bytes;
    if (stock_height < height) stock_height = height;
    stock_height = (stock_height + 1u) & ~UINT64_C(1);
    if (stock_height > INT_MAX || row_bytes > cap ||
            stock_height > (cap - 4u) / row_bytes) return -EOVERFLOW;
    memset(out, 0, sizeof(*out));
    out->footer.magic0 = WX_LAYOUT_MAGIC0;
    out->footer.magic1 = WX_LAYOUT_MAGIC1;
    out->footer.version = 1u;
    out->footer.format = format;
    out->footer.width = width;
    out->footer.height = height;
    out->footer.y_stride = (uint32_t)y_stride;
    out->footer.c_stride = (uint32_t)c_stride;
    out->footer.y_bytes = y_bytes;
    out->footer.c_bytes = c_bytes;
    out->footer.payload_bytes = payload;
    out->stock_width = (int)y_stride;
    out->stock_height = (int)stock_height;
    return 0;
}

static inline int wx_yuv_footer_validate(const struct wx_yuv_footer *footer,
        uint64_t capacity) {
    if (!footer || footer->magic0 != WX_LAYOUT_MAGIC0 ||
            footer->magic1 != WX_LAYOUT_MAGIC1 || footer->version != 1u ||
            capacity < sizeof(*footer) || capacity > (uint64_t)INT_MAX ||
            footer->allocation_bytes != capacity) return -EINVAL;
    struct wx_yuv_layout expected;
    int error = wx_yuv_layout_make(footer->width, footer->height, footer->format, &expected);
    if (error) return error;
    if (footer->y_stride != expected.footer.y_stride ||
            footer->c_stride != expected.footer.c_stride ||
            footer->y_bytes != expected.footer.y_bytes ||
            footer->c_bytes != expected.footer.c_bytes ||
            footer->payload_bytes != expected.footer.payload_bytes ||
            footer->payload_bytes > capacity - sizeof(*footer)) return -EINVAL;
    return 0;
}
#endif
