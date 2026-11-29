# The same build as a release file (tools/dist), unpacked into a small Debian.
#   docker build --build-arg VERSION=1.2.3 -t airplay2-sonos-bridge .
FROM debian:12 AS build
ARG VERSION=dev
COPY . /src
WORKDIR /src
RUN tools/dist "$VERSION" \
 && XDG_CACHE_HOME=/unpack dist/airplay2-sonos-bridge-linux-* --version \
 && mv /unpack/airplay2-sonos-bridge/* /opt/bridge

FROM debian:12-slim
RUN apt-get update -qq \
 && apt-get install -y --no-install-recommends python3 avahi-daemon dbus procps \
 && rm -rf /var/lib/apt/lists/* \
 # Avahi: its own name, so as not to clash with the host's, and no IPv6, with which
 # the Home app shows the speakers as not responding
 && sed -i -e 's/^#\?host-name=.*/host-name=airplay2-sonos-bridge/' -e 's/^use-ipv6=yes/use-ipv6=no/' \
    /etc/avahi/avahi-daemon.conf
COPY --from=build /opt/bridge /opt/bridge
COPY docker/entrypoint.sh /entrypoint.sh
ENV BRIDGE_HOME=/config
VOLUME /config
ENTRYPOINT ["/entrypoint.sh"]
