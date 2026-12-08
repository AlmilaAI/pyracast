FROM rabbitmq:4.4.1@sha256:081a2fa04e33290157429b45fd6ec58ac4ed4007d7851fdc33d9d18f626699d7
# The base ships a service manager the broker never runs; the image scan counts every binary in the image.
RUN rm /usr/bin/pebble
USER 999:999
