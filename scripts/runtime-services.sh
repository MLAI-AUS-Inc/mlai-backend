#!/usr/bin/env bash
# Source from the repository root. Optional activation is selected by deploy.sh;
# every optional writer still participates in shutdown and rollback discovery.
required_runtime_services=(web scheduler jobs-worker pulse-snapshot-worker memory-worker memory-scheduler password-email-worker community-email-worker startup-invite-worker mentor-booking-worker)
bridge_runtime_services=(bridge-worker bridge-retention)
analytics_runtime_services=(analytics-sync)
native_agent_runtime_services=(native-agent-worker)
community_agent_runtime_services=(community-agent-worker)
event_discount_runtime_services=(event-discount-worker)
shop_runtime_services=(shop-worker)
roo_points_runtime_services=(roo-points-worker)
managed_channel_runtime_services=(managed-channel-worker)
mentor_intro_runtime_services=(mentor-intro-worker)
# The transient handoff slot is managed explicitly, never normal startup.
handoff_runtime_services=(web-candidate)
all_runtime_writer_services=(
    "${required_runtime_services[@]}"
    "${bridge_runtime_services[@]}"
    "${analytics_runtime_services[@]}"
    "${handoff_runtime_services[@]}"
    "${native_agent_runtime_services[@]}"
    "${community_agent_runtime_services[@]}"
    "${event_discount_runtime_services[@]}"
    "${shop_runtime_services[@]}"
    "${roo_points_runtime_services[@]}"
    "${managed_channel_runtime_services[@]}"
    "${mentor_intro_runtime_services[@]}"
)
runtime_services=("${required_runtime_services[@]}")

# Removed services can outlive their Compose definitions. Target only the
# retired service in this project, leaving other containers and volumes alone.
remove_retired_service() {
    local ids
    ids=$(docker ps --all --quiet \
        --filter label=com.docker.compose.project=mlai-backend \
        --filter "label=com.docker.compose.service=$1") || return 1
    if [ -n "$ids" ]; then
        docker stop $ids || return 1
        docker rm $ids || return 1
    fi
}
