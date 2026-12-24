#!/usr/bin/env bash
# Deploy and update nami container service.
# Usage: bash deploy.sh            get the published image and start it
#        bash deploy.sh --build    build the image from this clone (after a change of the code, the prompts or the texts)
# Run it again to update; data is preserved in ./data.
set -euo pipefail

cd "$(dirname "$0")"

BUILD=0
case "${1:-}" in
    "") ;;
    --build) BUILD=1 ;;
    *) echo "Usage: bash deploy.sh [--build]" >&2; exit 1 ;;
esac

if [[ ! -f .env ]]; then
    echo "Missing .env configuration file; generated from template. Please configure and re-run:"
    cp .env.example .env
    chmod 600 .env
    echo "  vi .env    # Set TG_BOT_TOKEN, LLM_API_KEY and ALLOWED_CHAT_IDS (* for the first start)"
    exit 1
fi
chmod 600 .env

# Container runs as non-root user (uid 10001); host directory ownership must be aligned.
mkdir -p data
if [ "$(id -u)" -eq 0 ]; then
    chown -R 10001:10001 data
else
    # Container uses UID 10001; non-root user requires write permissions to ./data.
    if ! docker run --rm --user 10001:10001 -v "$(pwd)/data:/data" alpine:3.18 touch /data/.perm_check 2>/dev/null; then
        echo "[error] ./data is not writable by container user (UID 10001). Run 'sudo chown -R 10001:10001 data' or execute deploy.sh with sudo." >&2
        exit 1
    fi
    docker run --rm --user 10001:10001 -v "$(pwd)/data:/data" alpine:3.18 rm -f /data/.perm_check 2>/dev/null || true
fi

# Standard container and image single source of truth, aligned with docker-compose.yml.
CONTAINER_NAME="nami"
# The image of the service nami: NAMI_IMAGE, or the default of the file. `config --images` gives the images of all services
# (docker-compose.override.yml can add some) in no fixed order.
IMAGE_NAME="$(docker compose config 2>/dev/null | awk -v name="${CONTAINER_NAME}:" '/^  [^ ]/ { service = $1 } service == name && $1 == "image:" { print $2; exit }' || true)"
IMAGE_NAME="${IMAGE_NAME:-ghcr.io/yukiemiona/nami:latest}"
ROLLBACK_TAG="${DEPLOY_ROLLBACK_TAG:-nami:rollback-previous}"
HEALTH_TIMEOUT="${DEPLOY_HEALTH_TIMEOUT:-120}"
HEALTH_INTERVAL="${DEPLOY_HEALTH_INTERVAL:-3}"

# 0. Get the image while the running container still works. When this step fails, nothing changed.
if [[ "${BUILD}" -eq 1 ]]; then
    # The commit of the clone, for the Status tab of the control app (empty outside a git clone).
    NAMI_REVISION=$(git rev-parse --short=7 HEAD 2>/dev/null || true)
    export NAMI_REVISION
    echo "Building the image from this clone..."
    if ! docker compose build; then
        echo "[error] The build failed. The running container is not changed." >&2
        exit 1
    fi
else
    if [[ -n "$(git status --porcelain -- app locales prompts web-miuix Dockerfile requirements.txt constraints.txt 2>/dev/null || true)" ]]; then
        echo "Notice: this clone has changes that the published image does not have. To use them, run: bash deploy.sh --build"
    fi
    echo "Getting the image ${IMAGE_NAME}..."
    if ! docker compose pull; then
        echo "[error] The image did not download. The running container is not changed. To build it here, run: bash deploy.sh --build" >&2
        exit 1
    fi
fi

# 1. Record previous healthy image version for rollback
PREV_IMAGE_ID="$(docker inspect --format '{{.Image}}' "${CONTAINER_NAME}" 2>/dev/null || true)"
if [[ -n "${PREV_IMAGE_ID}" ]]; then
    # Strictly verify previous container is currently running and healthy
    PREV_STATUS=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "${CONTAINER_NAME}" 2>/dev/null || echo "unknown")
    if [[ "${PREV_STATUS}" == "healthy" || "${PREV_STATUS}" == "running" ]]; then
        docker tag "${PREV_IMAGE_ID}" "${ROLLBACK_TAG}" 2>/dev/null || true
        echo "Recorded previous healthy image baseline: ${PREV_IMAGE_ID:0:12} (${ROLLBACK_TAG})"
    else
        echo "Notice: Previous container state is ${PREV_STATUS} (unhealthy); resetting rollback baseline to prevent reverting to corrupted image"
        PREV_IMAGE_ID=""
    fi
fi

# 2. Pre-deployment database hot backup and retention guard (abort deployment on backup failure)
if [[ -f "./data/bot.db" && -f "./ops/backup_db.py" ]]; then
    echo "Performing pre-deployment database safety hot backup..."
    mkdir -p "./data/backups"
    BACKUP_OK=0
    for i in {1..10}; do
        BACKUP_RC=0
        BACKUP_OUT=$(python3 ./ops/backup_db.py --src ./data/bot.db --dest ./data/backups 2>&1) || BACKUP_RC=$?
        if [[ "${BACKUP_OUT}" =~ "尚未结束" || "${BACKUP_OUT}" =~ "锁被占用" ]]; then
            echo "Concurrent backup in progress; waiting for lock release (attempt ${i}/10)..."
            sleep 2
        elif [[ ${BACKUP_RC} -eq 0 && ("${BACKUP_OUT}" =~ "备份完成" || "${BACKUP_OUT}" =~ "Backup complete" || "${BACKUP_OUT}" =~ "已生成") ]]; then
            BACKUP_OK=1
            echo "Backup completed: ${BACKUP_OUT}"
            break
        elif [[ ${BACKUP_RC} -eq 0 ]]; then
            # Tolerate standard success output
            BACKUP_OK=1
            echo "Backup command succeeded: ${BACKUP_OUT}"
            break
        else
            echo "Backup execution exception (exit code ${BACKUP_RC}): ${BACKUP_OUT}" >&2
            sleep 2
        fi
    done
    if [[ ${BACKUP_OK} -ne 1 ]]; then
        echo "[error] Pre-deployment hot backup failed or snapshot unconfirmed; aborting release to protect data." >&2
        exit 1
    fi
    echo "Pre-deployment hot backup ready."
fi

# 3. Launch candidate container (protected execution against start failure)
echo "Stopping previous generation container to halt heartbeat writes..."
docker compose stop "${CONTAINER_NAME}" 2>/dev/null || true

if [[ -f "./data/heartbeat" ]]; then
    docker run --rm -v "$(pwd)/data:/data" --user 10001:10001 alpine:3.18 rm -f /data/heartbeat 2>/dev/null || rm -f "./data/heartbeat" 2>/dev/null || true
    if [[ -f "./data/heartbeat" ]]; then
        echo "[error] Failed to remove stale heartbeat file ./data/heartbeat; aborting to prevent false positive health." >&2
        exit 1
    fi
fi

echo "Starting candidate container..."
UP_SUCCESS=1
docker compose up -d --no-build --remove-orphans || UP_SUCCESS=0

ELAPSED=0
IS_HEALTHY=0
BOT_EXIT=0
LAST_HEALTH="start_failed"

if [ "${UP_SUCCESS}" -eq 1 ]; then
    # 4. Bounded timeout health check wait loop
    echo "Entering pre-release health probe wait loop (timeout: ${HEALTH_TIMEOUT}s)..."
    LAST_HEALTH="unknown"
    while [ "${ELAPSED}" -lt "${HEALTH_TIMEOUT}" ]; do
        RUNNING="$(docker inspect --format '{{.State.Running}}' "${CONTAINER_NAME}" 2>/dev/null || echo "false")"
        HEALTH_STATUS="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "${CONTAINER_NAME}" 2>/dev/null || echo "unknown")"
        # Docker keeps the exit code of the bot while the container waits for its next restart.
        EXITED="$(docker inspect --format '{{.State.Restarting}} {{.State.ExitCode}}' "${CONTAINER_NAME}" 2>/dev/null || echo "false 0")"
        LAST_HEALTH="${HEALTH_STATUS}"

        # Exit code 2: TG_BOT_TOKEN was refused or a setting is not valid. A restart gives the same result.
        if [ "${EXITED##* }" = "2" ] && { [ "${RUNNING}" != "true" ] || [ "${EXITED%% *}" = "true" ]; }; then
            BOT_EXIT=2
            echo "[error] The bot stopped with exit code 2: a setting in .env is not valid or TG_BOT_TOKEN was refused." >&2
            break
        fi

        if [ "${RUNNING}" != "true" ]; then
            echo "Candidate container terminated (State.Running=false, exit code ${EXITED##* })"
            break
        fi

        if [ "${HEALTH_STATUS}" = "healthy" ]; then
            IS_HEALTHY=1
            break
        fi

        sleep "${HEALTH_INTERVAL}"
        ELAPSED=$((ELAPSED + HEALTH_INTERVAL))
    done
else
    echo "[error] Candidate startup failed; routing to rollback recovery branch..." >&2
fi

# 5. Health check passed branch
if [ "${IS_HEALTHY}" -eq 1 ]; then
    echo "Candidate health check passed (elapsed: ${ELAPSED}s, status: healthy)"
    docker compose ps
    echo
    echo "Deployment succeeded. View runtime logs: docker compose logs -f"
    exit 0
fi

# 6. Candidate probe failure and automated rollback branch
echo "[error] Candidate failed health check (elapsed: ${ELAPSED}s, status: ${LAST_HEALTH})" >&2
echo "Outputting recent candidate container logs:" >&2
docker compose logs --tail=50 "${CONTAINER_NAME}" >&2 || true

if [[ -n "${PREV_IMAGE_ID}" ]] && docker image inspect "${ROLLBACK_TAG}" >/dev/null 2>&1; then
    echo "Executing automated rollback to restore previous known good version (${ROLLBACK_TAG})..."
    if docker tag "${ROLLBACK_TAG}" "${IMAGE_NAME}" 2>/dev/null; then
        docker compose up -d --no-build
    else   # a name with a digest (name@sha256:...) cannot move to another image
        echo "Notice: NAMI_IMAGE names a digest. Put its previous value back in .env, or the next start uses the failed image again." >&2
        NAMI_IMAGE="${ROLLBACK_TAG}" docker compose up -d --no-build
    fi

    echo "Rollback container restarted; confirming rollback health..."
    R_ELAPSED=0
    R_HEALTHY=0
    R_EXIT=0
    while [ "${R_ELAPSED}" -lt 60 ]; do
        R_RUNNING="$(docker inspect --format '{{.State.Running}}' "${CONTAINER_NAME}" 2>/dev/null || echo "false")"
        R_STATUS="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "${CONTAINER_NAME}" 2>/dev/null || echo "unknown")"
        R_EXITED="$(docker inspect --format '{{.State.Restarting}} {{.State.ExitCode}}' "${CONTAINER_NAME}" 2>/dev/null || echo "false 0")"
        if [ "${R_RUNNING}" = "true" ] && [ "${R_STATUS}" = "healthy" ]; then
            R_HEALTHY=1
            break
        fi
        # The previous image also refuses .env or the token: stop its restarts too.
        if [ "${R_EXITED##* }" = "2" ] && { [ "${R_RUNNING}" != "true" ] || [ "${R_EXITED%% *}" = "true" ]; }; then
            R_EXIT=2
            break
        fi
        sleep 3
        R_ELAPSED=$((R_ELAPSED + 3))
    done

    if [ "${R_HEALTHY}" -eq 1 ]; then
        echo "Rollback succeeded; service restored to healthy state."
    elif [ "${R_EXIT}" -eq 2 ]; then
        echo "[error] The previous image stopped with exit code 2. Stopping the container. Correct .env and run deploy.sh again." >&2
        docker compose stop "${CONTAINER_NAME}" >/dev/null 2>&1 || true
    else
        echo "Rollback container started; please inspect logs to verify runtime state." >&2
    fi
else
    echo "No previous image available for rollback; explicitly stopping failed candidate container..." >&2
    docker compose stop "${CONTAINER_NAME}" >/dev/null 2>&1 || docker compose stop >/dev/null 2>&1 || true
    if [ "${BOT_EXIT}" -eq 2 ]; then
        echo "Correct .env and run deploy.sh again." >&2
    fi
fi

# Exit code 2: the new image stopped with exit code 2 (a setting or the token), also after a rollback.
if [ "${BOT_EXIT}" -eq 2 ]; then
    exit 2
fi
exit 1
