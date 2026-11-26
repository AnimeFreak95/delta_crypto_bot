#!/usr/bin/env bash
set -euo pipefail

# Deploy Delta Exchange India 24/7 Bot to Google Cloud Always Free e2-micro VM.
# Usage: ./scripts/deploy_gcp_free.sh <GCP_PROJECT_ID> [ZONE]
# Always Free eligible zones: us-central1-a, us-west1-b, us-east1-b

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [ -f "${REPO_DIR}/.env.gcp" ]; then
  # shellcheck disable=SC1091
  source "${REPO_DIR}/.env.gcp"
fi

PROJECT_ID="${1:-${GCP_PROJECT_ID:-}}"
ZONE="${2:-${GCP_ZONE:-us-central1-a}}"
VM_NAME="delta-india-bot"
NETWORK_TAG="delta-bot-dashboard"

if [ -z "${PROJECT_ID}" ]; then
  echo "Usage: $0 <GCP_PROJECT_ID> [ZONE (default: us-central1-a)]"
  exit 1
fi

if ! command -v gcloud >/dev/null 2>&1; then
  echo "Error: gcloud CLI is not installed. Install it from https://cloud.google.com/sdk/docs/install"
  exit 1
fi

echo "Setting active project to ${PROJECT_ID}..."
gcloud config set project "${PROJECT_ID}"

echo "Enabling Compute Engine API (if not already enabled)..."
gcloud services enable compute.googleapis.com --project="${PROJECT_ID}"

# Create firewall rule for dashboard port 8080 (optional; you can also use SSH tunnel)
if ! gcloud compute firewall-rules describe allow-delta-bot-8080 --project="${PROJECT_ID}" >/dev/null 2>&1; then
  echo "Creating firewall rule for TCP 8080..."
  gcloud compute firewall-rules create allow-delta-bot-8080 \
    --project="${PROJECT_ID}" \
    --allow=tcp:8080 \
    --target-tags="${NETWORK_TAG}" \
    --source-ranges=0.0.0.0/0 \
    --description="Allow Delta Bot Dashboard on port 8080"
fi

# Create Always Free e2-micro VM (30GB pd-standard HDD is within Always Free 30GB limit)
if ! gcloud compute instances describe "${VM_NAME}" --zone="${ZONE}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  echo "Creating Always Free e2-micro VM (${VM_NAME}) in ${ZONE}..."
  gcloud compute instances create "${VM_NAME}" \
    --project="${PROJECT_ID}" \
    --zone="${ZONE}" \
    --machine-type=e2-micro \
    --image-family=ubuntu-2404-lts-amd64 \
    --image-project=ubuntu-os-cloud \
    --boot-disk-size=30GB \
    --boot-disk-type=pd-standard \
    --tags="${NETWORK_TAG}"
else
  echo "VM ${VM_NAME} already exists in ${ZONE}."
fi

echo "Packaging bot source (excluding .venv, .pytest_cache, data, .env.gcp)..."
TAR_PATH="/tmp/delta_bot_deploy.tar.gz"
tar --exclude=".venv" --exclude=".pytest_cache" --exclude="__pycache__" --exclude="data/*.db*" --exclude=".env.gcp" -czf "${TAR_PATH}" -C "${REPO_DIR}" .

echo "Ensuring non-interactive GCP SSH key exists..."
if [ ! -f "$HOME/.ssh/google_compute_engine" ]; then
  mkdir -p "$HOME/.ssh"
  chmod 700 "$HOME/.ssh"
  ssh-keygen -t rsa -b 2048 -f "$HOME/.ssh/google_compute_engine" -N "" -q
fi

echo "Uploading and provisioning VM..."
gcloud compute scp --quiet "${TAR_PATH}" "${VM_NAME}:/tmp/delta_bot_deploy.tar.gz" --zone="${ZONE}" --project="${PROJECT_ID}"
rm -f "${TAR_PATH}"

gcloud compute ssh --quiet "${VM_NAME}" --zone="${ZONE}" --project="${PROJECT_ID}" --command="
  sudo mkdir -p /opt/delta_bot &&
  sudo chown -R \$USER:\$USER /opt/delta_bot &&
  tar -xzf /tmp/delta_bot_deploy.tar.gz -C /opt/delta_bot &&
  rm -f /tmp/delta_bot_deploy.tar.gz &&
  chmod +x /opt/delta_bot/scripts/gcp_vm_startup.sh &&
  /opt/delta_bot/scripts/gcp_vm_startup.sh
"

EXTERNAL_IP=$(gcloud compute instances describe "${VM_NAME}" --zone="${ZONE}" --project="${PROJECT_ID}" --format='get(networkInterfaces[0].accessConfigs[0].natIP)')
echo ""
echo "========================================================"
echo "Bot is running 24/7 on GCP Always Free e2-micro!"
echo "Dashboard URL : http://${EXTERNAL_IP}:8080"
echo "SSH Logs      : gcloud compute ssh ${VM_NAME} --zone=${ZONE} --command='sudo journalctl -u delta_bot -f'"
echo "========================================================"
