#!/bin/bash
set -e

# Function for logging
log() {
    echo "[$(date +'%Y-%m-%d %H:%M:%S')] $1"
}

# Handle termination signals
trap 'log "Received SIGTERM or SIGINT, shutting down..."; sudo service openvswitch-switch stop; kill "$DOCKERD_PID" 2>/dev/null; exit 0' TERM INT

# Startup message
log "Starting Mininet Docker container..."

# Start Open vSwitch service
log "Starting Open vSwitch service..."
sudo service openvswitch-switch start || {
    log "ERROR: Failed to start Open vSwitch service"
    exit 1
}

# Print OVS status
log "Open vSwitch is running with the following configuration:"
sudo ovs-vsctl show

# Start the nested Docker daemon (needed for ContainerHost nodes)
log "Starting Docker daemon..."
# A restart keeps the container's files, so the last run's pid files are
# still here; dockerd refuses to start if one names a live process.
rm -f /var/run/docker.pid /var/run/docker/containerd/containerd.pid
dockerd >/var/log/dockerd.log 2>&1 &
DOCKERD_PID=$!
for _ in $(seq 1 30); do
    [ -S /var/run/docker.sock ] && break
    sleep 1
done
if [ ! -S /var/run/docker.sock ]; then
    log "ERROR: Docker daemon did not start; see /var/log/dockerd.log"
fi

# A Lab that did not stop cleanly (serve killed, a crash, a power loss)
# leaves its objects behind; in host mode they are on the host itself.
# Nothing runs yet, so the sweep cannot kill a live server.
log "Removing what an unclean exit left behind..."
python -m mniplab cleanup >/var/log/mniplab-cleanup.log 2>&1 ||
    log "WARNING: cleanup failed; see /var/log/mniplab-cleanup.log"

# Execute the command passed to docker
log "Initialization complete"
exec "$@"