# Hosting BioHive on Azure for Students

This guide puts the dashboard on a public HTTPS address using a free Azure virtual machine (VM). It follows
the setup in [hosting.md](hosting.md): the app runs in Docker behind Caddy, which gets the HTTPS
certificate. Allow about 30–45 minutes.

**You need:** an Azure for Students subscription ([azure.microsoft.com/free/students](https://azure.microsoft.com/en-us/free/students/)),
a terminal with `ssh`, and the repository's `dev` branch.

**Cost:** Azure lists 750 free hours a month of the small B-series VM sizes used here. The disk and public
IP address may use a little of the $100 student credit. Check **Cost Management** in the portal after a day.

---

## 1. Create the virtual machine

In the [Azure portal](https://portal.azure.com), choose **Create a resource → Virtual machine**.
Fill in these fields and leave the rest at their defaults:

| Field | Value |
| --- | --- |
| Subscription | Azure for Students |
| Resource group | Create new: `biohive` |
| Virtual machine name | `biohive` |
| Region | The one nearest your users. If a size below is not offered, try another region |
| Image | **Ubuntu Server 24.04 LTS – x64 Gen2** |
| Size | **Standard_B2ats_v2** (2 vCPU, 1 GiB). Choose a size marked *Free services eligible* |
| Authentication type | SSH public key |
| Username | `azureuser` |
| SSH public key source | Generate new key pair (or paste your own `~/.ssh/id_ed25519.pub`) |
| Public inbound ports | Allow selected ports |
| Select inbound ports | **SSH (22), HTTP (80), HTTPS (443)** |

Choose **Review + create → Create**. If you generated a key pair, download the `.pem` file when asked.
You cannot download it again later.

> Ports 80 and 443 must be open: Caddy needs both to get the certificate. If you missed them, open the VM →
> **Networking → Add inbound port rule**, and add 80 and 443 (TCP, Allow).

## 2. Give the VM a DNS name

You do not need to buy a domain. Azure gives the VM a free name.

1. Open the VM → **Overview** → next to **DNS name**, click **Not configured**.
2. Set **DNS name label** to something unique, such as `biohive-demo`, and click **Save**.
3. Note the full name it shows, for example `biohive-demo.southeastasia.cloudapp.azure.com`.
   This guide calls it `<DNS name>`.

## 3. Connect over SSH

On your computer:

```bash
chmod 400 ~/Downloads/biohive_key.pem          # the key file you downloaded
ssh -i ~/Downloads/biohive_key.pem azureuser@<DNS name>
```

Answer `yes` to the fingerprint question. All remaining steps run on the VM.

## 4. Add swap space

The VM has only 1 GiB of memory, which is not enough to build the dashboard. Add 2 GiB of swap:

```bash
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
free -h                                         # "Swap: 2.0Gi" means it worked
```

## 5. Install Docker

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER
newgrp docker                                   # use the new group without logging out
docker run --rm hello-world                     # prints "Hello from Docker!"
```

## 6. Get the code

```bash
git clone -b dev https://github.com/lalaa-a/BioHive.git
cd BioHive
```

## 7. Set the address and the tokens

Make two tokens, one for operators and one for viewers:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"     # operator token
python3 -c "import secrets; print(secrets.token_urlsafe(32))"     # viewer token
```

Create the settings file and fill it in:

```bash
cp deploy/hosting/.env.example deploy/hosting/.env
nano deploy/hosting/.env
```

```ini
BIOHIVE_DOMAIN=<DNS name>
BIOHIVE_TOKEN=<operator token>
BIOHIVE_VIEW_TOKEN=<viewer token>
```

Save with `Ctrl+O`, `Enter`, then exit with `Ctrl+X`. Keep both tokens somewhere safe, such as a password
manager. Never commit `.env`.

## 8. Start it

```bash
docker compose -f deploy/hosting/compose.yml --env-file deploy/hosting/.env up -d --build
```

The first build takes about 5–10 minutes on this VM. Then check that it runs:

```bash
docker compose -f deploy/hosting/compose.yml --env-file deploy/hosting/.env ps
docker compose -f deploy/hosting/compose.yml --env-file deploy/hosting/.env logs caddy | grep -i "certificate obtained"
```

Both services should be `running`, and the second command should print a line once Caddy has the
certificate (about a minute after start).

### If the build fails on the VM: build on your own computer

On our first VM, every package download from pypi.org timed out during the build (`Read timed out`, then
`No matching distribution found for pydantic`), even though `curl https://pypi.org` worked on the VM. We did
not find the cause. Building the same image on a laptop and sending it to the VM worked.

You need Docker on your computer, and the computer must have the same kind of processor as the VM: an Intel or
AMD (x86-64) computer for the B2ats v2 size in step 1. On your computer, in the repository on the `dev` branch:

```bash
git switch dev && git pull
docker build -t biohive:latest .
docker save biohive:latest | gzip | ssh -i ~/Downloads/<key file>.pem azureuser@<DNS name> 'gunzip | docker load'
```

The upload is about 200 MB and prints nothing until it ends with `Loaded image: biohive:latest`. Then on the VM:

```bash
cd ~/BioHive && git pull
docker tag biohive:latest hosting-app
docker compose -f deploy/hosting/compose.yml --env-file deploy/hosting/.env up -d
```

The tag must be exactly `hosting-app`: that is the name Docker Compose gives this project's image (folder
`hosting`, service `app`). `up -d` without `--build` starts that image instead of building again. Repeat these
steps to deploy a newer `dev`.

## 9. Open it

Go to `https://<DNS name>`. You should see the sign-in screen.

- Sign in with the **operator token** to watch and act: orders, pause, speed, faults and safety stops.
- Give the **viewer token** to anyone who should only watch, such as graders or visitors. The dashboard hides
  the controls for them, and the API refuses their actions.

Quick check from any computer: `curl https://<DNS name>/api/health` returns `{"ok":true}`.

---

## Everyday tasks

All commands run on the VM, in the `BioHive` folder. To save typing, first define:

```bash
alias bh='docker compose -f deploy/hosting/compose.yml --env-file deploy/hosting/.env'
```

| Task | Command |
| --- | --- |
| Deploy the latest `dev` | `git pull && bh up -d --build`, or build on your computer (step 8) |
| See the app's log | `bh logs -f app` |
| Restart | `bh restart` |
| Stop the site | `bh down` |
| Sign everyone out | Change the token in `.env`, then `bh up -d` |

**To save credit when nobody needs the site,** stop the VM in the portal (**Overview → Stop**). Start it
again before a demo. The containers come back by themselves, and the DNS name stays the same.

## Troubleshooting

| Problem | Likely cause and fix |
| --- | --- |
| The browser cannot reach the site | Port 80 or 443 is closed: see step 1. Check that `bh ps` shows both services running |
| Caddy's log shows certificate errors | `BIOHIVE_DOMAIN` must match the DNS name exactly, and ports 80 and 443 must be open. Fix it, then run `bh restart caddy` |
| The build stops with `Killed` or exit code 137 | The VM ran out of memory: check that swap is on (`free -h`, step 4), then build again |
| `npm ci` fails during the build | Usually a network error. Run the same command again |
| `pip install` times out during the build (`Read timed out`, `No matching distribution found`) | The VM cannot download from pypi.org inside the build; trying again and `docker build --network host` did not help on our VM. Build on your computer and send the image (step 8) |
| `ssh` says `Identity file ... not accessible` and `Permission denied (publickey)` | The key file's name or path is wrong. File names are case-sensitive: `BioHive_key.pem` is not `biohive_key.pem`. Check with `ls ~/Downloads/*.pem` |
| The app exits at start | A token is missing, shorter than 16 characters, or the two tokens are the same. Fix `.env` and run `bh up -d` |
| Sign-in is refused with 429 | 10 wrong tokens in 5 minutes. Behind Caddy, every user counts as one address, so one person's typos lock everyone out for 5 minutes. Wait, or run `bh restart app` |
| `permission denied` from docker | Log out and back in once, so the `docker` group from step 5 applies |

## Limits

These come from the hosting design ([hosting.md](hosting.md)):

- **Shared tokens, not user accounts.** Nobody's actions are recorded by name.
- **One simulation for everyone.** All signed-in users see and change the same simulated warehouse.
- **A restart resets the simulation.** It runs on an in-memory database inside the container.
