FROM alpine:3.22
# Owner label: container pruning keeps images that carry it even when no container uses them
# (tunnel containers are started on demand with --rm).
LABEL org.macos-platform.owner="vpnbox"
# openconnect brings vpnc-scripts: every route and DNS change stays inside the container netns.
# socat provides both the port forwards and the health probe (busybox nc lacks -z).
RUN apk add --no-cache openconnect socat
COPY entrypoint.sh health.sh /
RUN chmod +x /entrypoint.sh /health.sh
# The start period leaves time for the password and second-factor confirmation.
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 CMD /health.sh
ENTRYPOINT ["/entrypoint.sh"]
