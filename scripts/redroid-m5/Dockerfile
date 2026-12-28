FROM redroid/redroid@sha256:5a42a569ee1d7c71796c0385e906cbaa4c3e0a162a56d9f26b29bdb1befac13b

# build-image.sh stages both files as mode 0644; COPY preserves that mode.
# Avoid --chmod so this recipe also works with the VM's existing legacy builder.
COPY --chown=0:0 gralloc.redroid.so /vendor/lib64/hw/gralloc.redroid.so
COPY --chown=0:0 gralloc.redroid.stock.so /vendor/lib64/hw/gralloc.redroid.stock.so
