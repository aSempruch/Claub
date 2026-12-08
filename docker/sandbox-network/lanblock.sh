#!/bin/sh
set -eu

rules() {
    iptables -t mangle -S
    iptables -S
    ip6tables -S
}

check() {
    test -s /run/rules.sha256
    test "$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6)" = 1
    test "$(rules | sha256sum)" = "$(cat /run/rules.sha256)"
}

if [ "${1:-}" = check ]; then
    check
    exit
fi

# Close egress before configuring it. No sandbox is admitted before health passes.
iptables -P OUTPUT DROP
iptables -P INPUT DROP
iptables -P FORWARD DROP
ip6tables -P OUTPUT DROP
ip6tables -P INPUT DROP
ip6tables -P FORWARD DROP

# mangle OUTPUT precedes Docker's DNS DNAT: 127.0.0.11 cannot bypass this.
iptables -t mangle -N CLAUB_EGRESS
iptables -t mangle -A OUTPUT -j CLAUB_EGRESS
iptables -t mangle -A CLAUB_EGRESS -d 127.0.0.1/32 -j RETURN
for range in 0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 \
    169.254.0.0/16 172.16.0.0/12 192.0.0.0/24 192.0.2.0/24 \
    192.168.0.0/16 198.18.0.0/15 198.51.100.0/24 203.0.113.0/24 \
    224.0.0.0/4 240.0.0.0/4; do
    iptables -t mangle -A CLAUB_EGRESS -d "$range" -j DROP
done
iptables -t mangle -A CLAUB_EGRESS -j RETURN
iptables -A INPUT -i lo -j ACCEPT
iptables -A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
# Only TCP/UDP internet traffic; no IP tunnels or other protocol escapes.
iptables -A OUTPUT -p tcp -j ACCEPT
iptables -A OUTPUT -p udp -j ACCEPT
rules | sha256sum > /run/rules.sha256
check

# Exiting never removes the rules; surviving sandbox namespaces stay filtered.
trap 'exit 0' TERM INT
while :; do
    sleep 60 &
    wait $!
done
