# Forward proxy for the task's agent container. main sits on an internal
# network with no route out; this is its only way to the internet, and it
# forwards only to the hosts in allowlist (OpenAI, for Codex).
FROM alpine:3.22

RUN apk add --no-cache tinyproxy

COPY tinyproxy.conf /etc/tinyproxy/tinyproxy.conf
COPY allowlist /etc/tinyproxy/allowlist

EXPOSE 3128

HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=12 \
    CMD nc -z 127.0.0.1 3128

CMD ["tinyproxy", "-d", "-c", "/etc/tinyproxy/tinyproxy.conf"]
