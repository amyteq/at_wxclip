#include "wx_yuv_layout.h"
#include <assert.h>
#include <stdio.h>
int main(void) {
    struct wx_yuv_layout l;
    assert(wx_yuv_layout_make(640, 360, WX_FORMAT_YV12, &l) == 0);
    assert(l.footer.y_stride == 640 && l.footer.c_stride == 320);
    assert(l.footer.y_bytes == 230400 && l.footer.c_bytes == 57600);
    assert(l.footer.payload_bytes == 345600);
    assert(l.stock_width == 640 && l.stock_height == 360);
    l.footer.allocation_bytes = 462848;
    assert(wx_yuv_footer_validate(&l.footer, 462848) == 0);
    assert(wx_yuv_footer_validate(&l.footer, 345600) != 0);
    l.footer.c_stride++;
    assert(wx_yuv_footer_validate(&l.footer, 462848) != 0);
    assert(wx_yuv_layout_make(642, 362, WX_FORMAT_YV12, &l) == 0);
    assert(l.footer.y_stride == 656 && l.footer.c_stride == 336);
    assert(l.stock_width == 656 && l.stock_height == 362);
    assert(wx_yuv_layout_make(2, 2, WX_FORMAT_YV12, &l) == 0);
    assert(l.footer.payload_bytes == 64 && l.stock_height == 4);
    assert(wx_yuv_layout_make(640, 360, WX_FORMAT_YCBCR_420_888, &l) == 0);
    assert(l.footer.format == WX_FORMAT_YCBCR_420_888);
    assert(wx_yuv_layout_make(0, 360, WX_FORMAT_YV12, &l) == -EINVAL);
    assert(wx_yuv_layout_make(641, 360, WX_FORMAT_YV12, &l) == -EINVAL);
    assert(wx_yuv_layout_make(640, 361, WX_FORMAT_YV12, &l) == -EINVAL);
    assert(wx_yuv_layout_make(640, 360, 1, &l) == -EINVAL);
    assert(wx_yuv_layout_make(UINT32_MAX - 1u, UINT32_MAX - 1u, WX_FORMAT_YV12, &l) != 0);
    assert(wx_yuv_layout_make(INT_MAX - 1u, 2, WX_FORMAT_YV12, &l) != 0);
    for (unsigned w = 2; w <= 1026; w += 2) for (unsigned h = 2; h <= 34; h += 2) {
        assert(wx_yuv_layout_make(w, h, WX_FORMAT_YV12, &l) == 0);
        uint64_t capacity = ((uint64_t)l.stock_width * l.stock_height * 2u + 4u + 4095u) & ~UINT64_C(4095);
        l.footer.allocation_bytes = capacity;
        assert(wx_yuv_footer_validate(&l.footer, capacity) == 0);
        assert(l.footer.payload_bytes + sizeof(l.footer) <= capacity);
        assert((l.footer.y_stride & 15u) == 0 && (l.footer.c_stride & 15u) == 0);
    }
    puts("YV12 geometry, overflow, metadata, and capacity tests passed");
    return 0;
}
