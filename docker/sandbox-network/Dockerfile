FROM alpine:3.22
RUN apk add --no-cache iptables
COPY lanblock.sh /usr/local/bin/lanblock
RUN chmod 755 /usr/local/bin/lanblock
# The bridge starts one container from this image per sandbox job, so between
# jobs nothing uses it. Without this label the weekly `docker image prune -a`
# deletes it and every sandbox call fails until it is rebuilt.
LABEL claub.prune=keep
ENTRYPOINT ["/usr/local/bin/lanblock"]
