# Mini PC Primary Server + Cloudflare Failover Setup

This folder contains the runtime files for running **My Garmin Coach** silently in the background on the **GMKtec NucBox G10 Mini PC** (Windows 11), fronted by the Cloudflare Worker failover router (`deploy/cloudflare-worker/`).

---

## Step 1: One-Time SSH Setup on the Mini PC (2 minutes)

Open **PowerShell as Administrator** on the Mini PC (with keyboard/mouse/monitor attached this one time) and run:

```powershell
# 1. Install and start Windows OpenSSH Server
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Start-Service sshd
Set-Service -Name sshd -StartupType 'Automatic'

# 2. Print the username and local IP so you can SSH from your Mac
Write-Host "SSH command to run on your Mac:"
$ip = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -like "192.168.*" -or $_.IPAddress -like "10.*" } | Select-Object -First 1).IPAddress
Write-Host "ssh $env:USERNAME@$ip"
```

> **Mesh Wi-Fi Tip:** In your home Mesh router app, reserve this local IP for the Mini PC (DHCP Reservation / "Static IP") so `ssh <user>@<ip>` never changes.

---

## Step 2: Connect from Your Mac via SSH

From your Mac terminal (or in a fresh Claude session dedicated to Mini PC setup):

```bash
# Optional: copy your Mac SSH public key so you never need a password again
ssh-copy-id <MINI_PC_USER>@<MINI_PC_IP>

# Connect to the Mini PC
ssh <MINI_PC_USER>@<MINI_PC_IP>
```

---

## Step 3: Deploy the Cloudflare Worker (`deploy/cloudflare-worker`)

On your Mac:

```bash
cd deploy/cloudflare-worker
npx wrangler login
npx wrangler kv namespace create ROUTER_KV
# Paste the returned id into deploy/cloudflare-worker/wrangler.toml
npx wrangler secret put MINIPC_SYNC_SECRET
npx wrangler deploy
```

Also add `CLOUDFLARE_WORKER_URL` and `MINIPC_SYNC_SECRET` to GitHub repo secrets (`Settings -> Secrets and variables -> Actions`).

---

## Step 4: Copy Files & Start the Stack on the Mini PC

From your Mac:

```bash
scp deploy/minipc/docker-compose.minipc.yml deploy/minipc/registrar.py deploy/minipc/setup-windows.ps1 <MINI_PC_USER>@<MINI_PC_IP>:C:/garmincoach/
```

On the Mini PC (via SSH):

1. Create `C:\garmincoach\.env.prod` with the production environment variables (`DATABASE_URL`, `GARMINCOACH_SECRET_KEY`, `JWT_SECRET`, `BOOTSTRAP_SECRET`, `APP_URL`, `GOOGLE_CLIENT_ID`, `GEMINI_API_KEY`, `WORKER_URL`, `MINIPC_SYNC_SECRET`, `WATCHTOWER_HTTP_API_TOKEN`).
2. Run `powershell -ExecutionPolicy Bypass -File C:\garmincoach\setup-windows.ps1`.
3. Start the stack:
   ```powershell
   cd C:\garmincoach
   docker compose -f docker-compose.minipc.yml up -d
   ```
4. Verify registration on your Mac:
   ```bash
   curl -s https://garmincoach.<handle>.workers.dev/__minipc/status
   ```
