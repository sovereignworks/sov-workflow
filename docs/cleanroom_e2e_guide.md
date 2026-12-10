# SovereignWorks Clean-Room Full-System E2E & Exploratory Lunduke Guide

## Purpose
Verify the entire SovereignWorks + 4-App SOV ecosystem from released `main` branches in an isolated, disposable Debian 12 / Ubuntu 24.04 Proxmox VM or LXC container with zero dev mounts, zero `.env` leftovers, and zero production credentials.

## 1. Create a Fresh Disposable Proxmox LXC or VM
On your Proxmox host (or a fresh Ubuntu 24.04 / Debian 12 VM with `>= 4 GB RAM`, `>= 20 GB disk`, outbound HTTPS to GitHub, and **zero access** to home LAN / Tailscale secrets):

```bash
# Example Proxmox LXC (unprivileged Debian 12 with nesting=1 for bubblewrap/Chromium)
pct create 990 local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst \
  --hostname sov-cleanroom --cores 4 --memory 4096 --rootfs local-lvm:20 \
  --net0 name=eth0,bridge=vmbr0,ip=dhcp --features nesting=1 --unprivileged 1
pct start 990
```

## 2. Run the 1-Command Clean-Room Bootstrap & E2E Suite
Inside the clean-room VM/LXC (ensure `sov-workflow` is copied or installed in `PYTHONPATH`):

```bash
chmod +x scripts/bootstrap_cleanroom_vm.sh
./scripts/bootstrap_cleanroom_vm.sh --work-dir /opt/sov-cleanroom
```

For offline / air-gapped testing against local read-only repo mirrors:
```bash
./scripts/bootstrap_cleanroom_vm.sh --work-dir /tmp/sov-cleanroom --mirror-dir /mnt/readonly-mirrors --skip-apt
```

## 3. What Runs Automatically
1. **Pack Contract Gate (`sov-expert check-pack`):** Validates immutability, `<= 8 KB` index budget, `O_NOFOLLOW` `sov-app.toml`, and 3-way tool/policy parity across `codex-sage`, `cover-studio`, `publish-desk`, and `sovworks-ops`.
2. **Clean-Room Full-System E2E (`sov_workflow.cleanroom_e2e`):**
   - **CODEX:** Creates an article + 1920s Buffalo short story, verifies deterministic uncited-claim and 1929-in-1923 anachronism lint catches, fixes both, verifies atomic Undo/Redo, and exports Markdown + `sov.book.brief@1`.
   - **Cover Studio:** Renders real 300 DPI `kdp_ebook.jpg` (`1600x2560`) + paperback/hardcover PDFs (`pdfinfo` validated) + atomic Undo/Redo.
   - **Publishing (`sov-pub-kit`):** Validates EPUB3 archive (`mimetype` uncompressed first) + `sov.article.bundle@1` WXR 1.2 XML (`xmllint` validated) + **disposable WordPress dropped-response chaos recovery test** (proving strictly 1 remote post exists after worker restart and CAS-fenced reconciliation).
   - **4-App Mega-Shell & Negative Security Matrix:** Mounts all 4 packs, proves symlink `O_NOFOLLOW` rejection, `>8 KB` pack index rejection, 401/403 cookie/CSRF enforcement, cross-scope tamper denial, AppBridge bound-scope/frame denial, and Tier-2 single-use ticket replay denial.
3. **Exploratory Playwright Lunduke Loop (`sov_workflow.lunduke_explorer`):**
   ```bash
   python -m sov_workflow.lunduke_explorer \
     --app-name sov-shell --url http://127.0.0.1:8095/ \
     --out-dir /opt/sov-cleanroom/reports/lunduke --max-steps 20 --viewports desktop,phone
   ```
   Emits a JSON incident report, full-page PNG screenshot, and standalone runnable Playwright reproducer script for any defect (JS crash, HTTP 5xx, layout overflow, broken media, XSS execution, or **Silent-Failure Tripwire**).
