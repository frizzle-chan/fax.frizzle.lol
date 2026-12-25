#!/bin/sh
# Start Docker inside the devcontainer. The docker-in-docker feature would, but
# it supports only Debian- and RHEL-like images; Wolfi has the same packages.
docker info >/dev/null 2>&1 && exit

# Let Docker make cgroups for its containers: with cgroup v2 that takes a root
# group without processes of its own (as in Docker's own `dind` script).
cgroup=/sys/fs/cgroup
if [ -f $cgroup/cgroup.controllers ]; then
    mkdir -p $cgroup/init
    for _ in 1 2 3 4 5; do
        for pid in $(cat $cgroup/cgroup.procs); do
            echo "$pid" > $cgroup/init/cgroup.procs
        done 2>/dev/null
        sed 's/^/+/; s/ / +/g' $cgroup/cgroup.controllers > $cgroup/cgroup.subtree_control 2>/dev/null
        # Did it work? sed doesn't tell.
        grep -q memory $cgroup/cgroup.subtree_control && break
    done
fi

rm -f /var/run/docker.pid /var/run/docker/containerd/containerd.pid
setsid dockerd >/var/log/dockerd.log 2>&1 </dev/null &
for _ in $(seq 30); do
    docker info >/dev/null 2>&1 && exit
    sleep 1
done
echo "Docker did not start; see /var/log/dockerd.log" >&2
exit 1
