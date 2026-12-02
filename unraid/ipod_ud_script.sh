#!/bin/bash
# ==============================================================================
# Unraid Unassigned Devices (UD) Script for Automatic iPod Classic Sync
#
# Attach this script to your iPod's FAT32 data partition in Unraid:
#   Main -> Unassigned Devices -> Settings (gear icon) -> Device Script
# Enable "Auto Mount" on that partition so plugging in the iPod triggers sync
# automatically, unmounts cleanly when finished, and sends an Unraid notification.
# ==============================================================================

# --- User Configuration -------------------------------------------------------
MUSIC_DIR="/mnt/user/Media/Music"          # Unraid music library path
DOCKER_IMAGE="ghcr.io/welptheresthat/unraid_ipod_sync:latest"     # Or ghcr.io/<user>/unraid_ipod_sync:latest
IPOD_NAME="iPod"                           # Master playlist name on iPod
IPOD_GUID=""                               # Leave blank to auto-detect from USB serial
IPOD_MODEL="xC297"                         # Fallback model (xC297 = Classic 7th Gen 160GB)
SYNC_JOBS="4"                              # Parallel ffmpeg transcode workers
RESERVE_MB="256"                           # Free space safety buffer (MB)
DRY_RUN="false"                            # Set "true" to test without modifying iPod
AUTO_UNMOUNT="true"                        # Automatically unmount iPod after sync
NOTIFY_ON_START="true"                     # Send Unraid notification when sync starts
LOG_FILE="/var/log/ipod_sync.log"
# ------------------------------------------------------------------------------

NOTIFY="/usr/local/emhttp/webGui/scripts/notify"
LOCK_FILE="/var/run/ipod_sync.lock"

log() {
    local msg="[$(date '+%Y-%m-%d %H:%M:%S')] $*"
    echo "$msg" >> "$LOG_FILE"
    logger -t ipod-sync "$*"
}

send_notify() {
    local level="$1"   # normal | warning | alert
    local subject="$2"
    local description="$3"
    if [[ -x "$NOTIFY" ]]; then
        "$NOTIFY" -e "iPod Sync" -s "$subject" -d "$description" -i "$level"
    fi
}

detect_firewire_guid() {
    local dev="$1"
    local guid=""
    if command -v udevadm >/dev/null 2>&1 && [[ -n "$dev" ]]; then
        guid=$(udevadm info --query=property --name="$dev" 2>/dev/null \
            | awk -F= '/^ID_SERIAL_SHORT=/{print $2; exit}')
    fi
    # Fallback to UD's SERIAL env var if it ends with 16 hex chars
    if [[ ! "$guid" =~ ^[0-9A-Fa-f]{16}$ ]] && [[ -n "${SERIAL:-}" ]]; then
        local tail_hex="${SERIAL##*_}"
        if [[ "$tail_hex" =~ ^[0-9A-Fa-f]{16}$ ]]; then
            guid="$tail_hex"
        fi
    fi
    if [[ "$guid" =~ ^[0-9A-Fa-f]{16}$ ]]; then
        echo "$guid"
    fi
}

unmount_ipod() {
    if [[ "$AUTO_UNMOUNT" != "true" ]]; then
        log "AUTO_UNMOUNT is false; leaving $MOUNTPOINT mounted."
        return 0
    fi
    log "Flushing disk buffers and unmounting $DEVICE ($MOUNTPOINT)..."
    sync
    sleep 2
    if [[ -x "/usr/local/sbin/rc.unassigned" ]]; then
        /usr/local/sbin/rc.unassigned umount "$DEVICE" >> "$LOG_FILE" 2>&1
    else
        umount "$MOUNTPOINT" >> "$LOG_FILE" 2>&1
    fi
}

case "${ACTION:-}" in
    ADD)
        # Prevent overlapping syncs
        exec 200>"$LOCK_FILE"
        if ! flock -n 200; then
            log "Another iPod sync is already running; exiting."
            exit 0
        fi

        log "=== iPod connected: DEVICE=${DEVICE:-unknown} MOUNTPOINT=${MOUNTPOINT:-unknown} OWNER=${OWNER:-unknown} ==="

        if [[ -z "${MOUNTPOINT:-}" || ! -d "$MOUNTPOINT" ]]; then
            log "ERROR: Mountpoint '$MOUNTPOINT' does not exist."
            send_notify "alert" "iPod Sync Failed" "Mountpoint '$MOUNTPOINT' not found."
            exit 1
        fi

        if [[ ! -d "$MUSIC_DIR" ]]; then
            log "ERROR: Music directory '$MUSIC_DIR' does not exist."
            send_notify "alert" "iPod Sync Failed" "Music directory '$MUSIC_DIR' not found."
            unmount_ipod
            exit 1
        fi

        if ! docker info >/dev/null 2>&1; then
            log "ERROR: Docker daemon is not running."
            send_notify "alert" "iPod Sync Failed" "Docker daemon is not running on Unraid."
            exit 1
        fi

        DETECTED_GUID="$IPOD_GUID"
        if [[ -z "$DETECTED_GUID" ]]; then
            DETECTED_GUID=$(detect_firewire_guid "${DEVICE:-}")
        fi

        if [[ -n "$DETECTED_GUID" ]]; then
            log "Using FirewireGuid: $DETECTED_GUID"
        else
            log "WARNING: Could not auto-detect 16-char FirewireGuid from USB serial; relying on existing SysInfo."
        fi

        if [[ "$NOTIFY_ON_START" == "true" ]]; then
            send_notify "normal" "iPod Sync Started" "Syncing $MUSIC_DIR to $MOUNTPOINT (jobs=$SYNC_JOBS)..."
        fi

        RUN_TMP=$(mktemp -d /tmp/ipod_sync_XXXXXX)
        trap 'rm -rf "$RUN_TMP"' EXIT

        DOCKER_ARGS=(
            run --rm
            --name "ipod-sync-$$"
            -v "${MUSIC_DIR}:/music:ro"
            -v "${MOUNTPOINT}:/ipod:rw"
            -v "${RUN_TMP}:/run_out:rw"
            -e "IPOD_GUID=${DETECTED_GUID}"
            -e "IPOD_MODEL=${IPOD_MODEL}"
            -e "IPOD_NAME=${IPOD_NAME}"
            -e "SYNC_JOBS=${SYNC_JOBS}"
            -e "RESERVE_MB=${RESERVE_MB}"
            -e "DRY_RUN=${DRY_RUN}"
            -e "SUMMARY_FILE=/run_out/summary.json"
        )

        log "Launching ephemeral container: $DOCKER_IMAGE"
        docker "${DOCKER_ARGS[@]}" "$DOCKER_IMAGE" >> "$LOG_FILE" 2>&1
        SYNC_RC=$?

        SUMMARY_FILE="$RUN_TMP/summary.json"
        SUMMARY_MSG=""
        NOTIFY_LEVEL="normal"

        if [[ $SYNC_RC -eq 0 && -f "$SUMMARY_FILE" ]]; then
            if command -v jq >/dev/null 2>&1; then
                ADDED=$(jq -r '.added // 0' "$SUMMARY_FILE")
                UPDATED=$(jq -r '.updated // 0' "$SUMMARY_FILE")
                KEPT=$(jq -r '.kept // 0' "$SUMMARY_FILE")
                REMOVED=$(jq -r '.removed // 0' "$SUMMARY_FILE")
                SKIPPED=$(jq -r '.skipped_space // 0' "$SUMMARY_FILE")
                FAILED=$(jq -r '.failed // 0' "$SUMMARY_FILE")
                PLAYLISTS=$(jq -r '.playlists // 0' "$SUMMARY_FILE")
                ELAPSED=$(jq -r '.elapsed_sec // 0' "$SUMMARY_FILE")

                SUMMARY_MSG="Done in ${ELAPSED}s — Added: ${ADDED}, Updated: ${UPDATED}, Kept: ${KEPT}, Removed: ${REMOVED}, Playlists: ${PLAYLISTS}"
                if [[ "$SKIPPED" -gt 0 || "$FAILED" -gt 0 ]]; then
                    SUMMARY_MSG="${SUMMARY_MSG} (Skipped full: ${SKIPPED}, Failed: ${FAILED})"
                    NOTIFY_LEVEL="warning"
                fi
            else
                SUMMARY_MSG="iPod sync completed successfully. See $LOG_FILE for details."
            fi
        elif [[ $SYNC_RC -eq 0 ]]; then
            SUMMARY_MSG="iPod sync completed successfully."
        else
            NOTIFY_LEVEL="alert"
            SUMMARY_MSG="iPod sync failed (exit code $SYNC_RC). Check $LOG_FILE for details."
        fi

        unmount_ipod
        UMOUNT_RC=$?
        if [[ $UMOUNT_RC -ne 0 && "$AUTO_UNMOUNT" == "true" ]]; then
            NOTIFY_LEVEL="warning"
            SUMMARY_MSG="${SUMMARY_MSG} | WARNING: Auto-unmount failed — unmount manually in Unraid before unplugging."
        elif [[ "$AUTO_UNMOUNT" == "true" ]]; then
            SUMMARY_MSG="${SUMMARY_MSG} | Safe to unplug."
        fi

        log "$SUMMARY_MSG"
        if [[ $SYNC_RC -eq 0 ]]; then
            send_notify "$NOTIFY_LEVEL" "iPod Sync Complete" "$SUMMARY_MSG"
        else
            send_notify "alert" "iPod Sync Failed" "$SUMMARY_MSG"
        fi
        exit $SYNC_RC
        ;;

    REMOVE)
        log "iPod unmounted: ${MOUNTPOINT:-unknown}"
        ;;

    ERROR_MOUNT)
        log "ERROR: Failed to mount iPod (${DEVICE:-unknown})"
        send_notify "alert" "iPod Mount Failed" "Unassigned Devices could not mount ${DEVICE:-iPod}."
        ;;

    ERROR_UNMOUNT)
        log "ERROR: Failed to unmount iPod (${DEVICE:-unknown})"
        send_notify "warning" "iPod Unmount Failed" "Could not cleanly unmount ${DEVICE:-iPod}."
        ;;
esac
