#!/usr/bin/env bash
# SovereignWorks Clean-Room Full-System E2E & Exploratory Lunduke Bootstrap Script
# Target OS: Fresh Debian 12 / Ubuntu 24.04 Proxmox VM or LXC container (non-root or sudo).
# Usage:
#   ./bootstrap_cleanroom_vm.sh [--work-dir /opt/sov-cleanroom] [--mirror-dir /path/to/local/clones] [--skip-apt]
set -euo pipefail

WORK_DIR="/opt/sov-cleanroom"
MIRROR_DIR=""
SKIP_APT=0
ORG_URL="https://github.com/sovereignworks"
REPOS=(sov-expert sov-cover sov-pub-kit the-infinite-codex sov-shell sov-qa sov-agent sov-control sov-workflow)

while [[ $# -gt 0 ]]; do
  case "$1" in
    --work-dir) WORK_DIR="$2"; shift 2 ;;
    --mirror-dir) MIRROR_DIR="$2"; shift 2 ;;
    --skip-apt) SKIP_APT=1; shift ;;
    -h|--help)
      sed -n '2,6p' "$0"
      exit 0
      ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

echo "[cleanroom] Work dir: ${WORK_DIR}"
mkdir -p "${WORK_DIR}/repos" "${WORK_DIR}/reports"

if [[ "${SKIP_APT}" -eq 0 ]]; then
  echo "[cleanroom] Installing OS prerequisites (python3-venv, git, bubblewrap, xmllint, pdfinfo)..."
  sudo apt-get update -qq
  sudo apt-get install -y -qq \
    python3 python3-venv python3-pip git bubblewrap \
    libxml2-utils poppler-utils ca-certificates curl
fi

echo "[cleanroom] Cloning released main branches..."
for repo in "${REPOS[@]}"; do
  dest="${WORK_DIR}/repos/${repo}"
  if [[ -d "${dest}/.git" ]]; then
    git -C "${dest}" fetch origin --quiet || true
    git -C "${dest}" checkout main --quiet || true
    git -C "${dest}" pull --ff-only origin main --quiet || true
  elif [[ -n "${MIRROR_DIR}" && -d "${MIRROR_DIR}/${repo}" ]]; then
    git clone --depth 1 --branch main "${MIRROR_DIR}/${repo}" "${dest}"
  else
    git clone --depth 1 --branch main "${ORG_URL}/${repo}.git" "${dest}"
  fi
done

VENV="${WORK_DIR}/venv"
if [[ ! -x "${VENV}/bin/python" ]]; then
  echo "[cleanroom] Creating isolated Python virtual environment..."
  python3 -m venv "${VENV}"
fi
"${VENV}/bin/pip" install --quiet --upgrade pip
"${VENV}/bin/pip" install --quiet \
  fastapi uvicorn pydantic sqlalchemy pillow reportlab pyyaml jsonschema pytest httpx playwright python-multipart passlib bcrypt pyjwt dbos
if [[ ! -d "/opt/sovworks/ms-playwright" ]]; then
  "${VENV}/bin/playwright" install chromium
fi

export SOV_REPOS_ROOT="${WORK_DIR}/repos"
export PYTHONPATH="${WORK_DIR}/repos/sov-workflow:${WORK_DIR}/repos/sov-expert:${WORK_DIR}/repos/sov-cover:${WORK_DIR}/repos/sov-pub-kit:${WORK_DIR}/repos/the-infinite-codex:${WORK_DIR}/repos/sov-shell:${WORK_DIR}/repos/sov-qa:${WORK_DIR}/repos/sov-agent:${PYTHONPATH:-}"

echo "[cleanroom] Step 1/3: Validating all 4 SOV App Expert Packs via sov-expert check-pack..."
for pack in \
  "${WORK_DIR}/repos/the-infinite-codex/packs/codex-sage" \
  "${WORK_DIR}/repos/sov-cover/packs/cover-studio" \
  "${WORK_DIR}/repos/sov-pub-kit/packs/publish-desk" \
  "${WORK_DIR}/repos/sov-control/packs/sovworks-ops"; do
  "${VENV}/bin/python" -m sov_expert.cli --json check-pack "${pack}"
done

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_DIR="${WORK_DIR}/reports/run_${STAMP}"
mkdir -p "${OUT_DIR}"

echo "[cleanroom] Step 2/3: Running Clean-Room Full-System E2E Harness..."
"${VENV}/bin/python" -m sov_workflow.cleanroom_e2e --out-dir "${OUT_DIR}"

echo "[cleanroom] Step 3/3: Running unit test smoke across core repos..."
"${VENV}/bin/python" -m pytest -q "${WORK_DIR}/repos/sov-expert/tests"
"${VENV}/bin/python" -m pytest -q "${WORK_DIR}/repos/sov-cover/tests"
"${VENV}/bin/python" -m pytest -q "${WORK_DIR}/repos/sov-shell/tests"
(cd "${WORK_DIR}/repos/sov-pub-kit" && "${VENV}/bin/python" -W error -m unittest discover -s tests -q)

echo "[cleanroom] ALL CLEAN-ROOM CHECKS PASSED! Report: ${OUT_DIR}/cleanroom_e2e_report.json"
