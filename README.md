# OCI Always Free A1 retry launcher

**English** | [简体中文](README.zh-CN.md)

Keeps retrying the creation of an Oracle Cloud (OCI) Always Free Ampere A1 instance (ARM, 2 OCPU / 12 GB by default) until capacity frees up. It works in any region: the script always targets your account's **home region**, the only region where Always Free resources can be created.

## What it does

- Waits and retries on `Out of host capacity`, every 120 seconds by default. Backs off exponentially (up to 30 minutes) on HTTP 429 or network failures.
- Rotates through every availability domain (AD) in the region. Ashburn, Phoenix and Frankfurt, for example, have three each.
- **Never launches twice.** When a result is ambiguous, such as a timeout, it retries with the same OCI retry token, so OCI treats it as the same request. Once a launch is accepted, the instance ID goes into a local state file, and later runs only check that instance.
- **Free by default.** Before each attempt it adds up the A1 instances and volumes you already have, and stops if the launch would go beyond the Always Free allowance (2 OCPU / 12 GB of A1, 200 GB of block storage). Larger launches need an explicit `--allow-paid`.
- Stops on errors that are not about capacity, such as missing permissions or exhausted limits, instead of retrying forever.
- Picks the newest Ubuntu or Oracle Linux ARM image and finds your one public subnet. With no network yet, the `network` command creates one.
- Optional `--keepalive` installs a lowest-priority CPU load at first boot so Oracle never reclaims the VM as idle (see below).

The only dependency is Oracle's official Python SDK (`oci`). Credentials and state stay on your machine.

## Setup (about 10 minutes)

You need macOS or Linux (on Windows, use WSL) and Python 3.9 or newer.

### 1. Sign up and note your home region

The region you choose at sign-up is your home region and **cannot be changed later**. Popular regions (Tokyo, Seoul, Singapore, Osaka and others) are very hard to get A1 capacity in. If you have not signed up yet, a quieter region makes this much easier.

### 2. Create an API signing key and `~/.oci/config`

1. In the Console, open the profile menu (top right) → **My profile** → **API keys** → **Add API key**.
2. Choose **Generate API key pair**, download the **private key** (`.pem`), then click **Add**.
3. Copy the configuration preview into `~/.oci/config` and set `key_file` to where you saved the private key:

   ```ini
   [DEFAULT]
   user=ocid1.user.oc1..xxxx
   fingerprint=xx:xx:...
   tenancy=ocid1.tenancy.oc1..xxxx
   region=us-ashburn-1        # must be your home region
   key_file=~/.oci/oci_api_key.pem
   ```

4. Lock down the files: `chmod 600 ~/.oci/config ~/.oci/oci_api_key.pem`.

### 3. Create an SSH key (to log in to the new VM)

```sh
ssh-keygen -t ed25519 -f ~/.ssh/oci-free -C oci-free
```

This creates the private key `~/.ssh/oci-free` and the public key `~/.ssh/oci-free.pub`. The script only needs the **public** key.

### 4. Get the script and install the SDK

```sh
git clone https://github.com/zjywlive/oci-a1-retry.git
cd oci-a1-retry
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

### 5. Network (once)

New accounts usually have no VCN. This command creates a VCN, an internet gateway, a default route and one public subnet. The default security list already allows SSH (port 22). If you already have a public subnet, it does nothing.

```sh
python oci_retry.py network
```

## Usage

Run a read-only check first. It creates nothing, and verifies your credentials, home region, image, subnet and free allowance:

```sh
python oci_retry.py plan --ssh-public-key ~/.ssh/oci-free.pub --keepalive
```

If that passes, start retrying:

```sh
python oci_retry.py run --ssh-public-key ~/.ssh/oci-free.pub --keepalive
```

On success it prints the public IP and the login command, for example:

```sh
ssh -i ~/.ssh/oci-free ubuntu@<public-ip>
```

**Keeping it running**:
- macOS: prefix the command with `caffeinate -i` to prevent idle sleep (closing the lid still sleeps).
- Linux server: run it inside `tmux` or `screen` so it survives logging out.
- Press `Ctrl+C` to stop. Rerun the same command to resume; it will not launch a second instance.

### Options

| Option | Default | Description |
|---|---|---|
| `--ocpus` / `--memory` | 2 / 12 | Shape size. Anything beyond the free allowance needs `--allow-paid` |
| `--boot-gb` | 100 | Boot volume size, minimum 50. All volumes together are free up to 200 GB |
| `--os` | `ubuntu` | `ubuntu` or `oracle-linux` (login user `ubuntu` or `opc`) |
| `--os-version` | Ubuntu 24.04 / OL 9 | For example `22.04`, `26.04`, `8`, `10` |
| `--minimal` | off | Use the Ubuntu Minimal image (smaller; install common tools yourself) |
| `--name` | `free-a1` | Instance name. Refuses to run if an instance with that name exists |
| `--ad` | all, rotating | Only try some ADs, for example `--ad 1` or `--ad 1,3` |
| `--interval` | 120 | Seconds between attempts, minimum 30 |
| `--keepalive` | off | Install the keep-alive load, see below |
| `--subnet-id` | auto | Which public subnet to use when you have several |
| `--image-id` | auto | Use a specific image OCID |
| `--profile` / `--oci-config` | `DEFAULT` / `~/.oci/config` | Use another OCI config |
| `--allow-paid` | off | Skip the free-allowance checks. **You may be charged** |

## Tips for getting capacity

- **Upgrading to Pay As You Go helps the most.** Many people report weeks of failures on a Free Tier account, then success within minutes to a day after upgrading. Always Free resources stay free after the upgrade. The upgrade places a temporary hold of about $100 on your card, which is released. Oracle does not promise upgraded accounts get capacity first, so this is experience, not a guarantee. **Stop the script before you upgrade** so it cannot launch a second instance when the upgrade takes effect.
- No need for very short intervals: 60–120 seconds is plenty, and shorter intervals invite HTTP 429.
- Smaller shapes fit into free gaps more easily, but growing an instance later needs capacity too.
- In popular regions such as Tokyo, Seoul or Singapore, weeks to months of waiting on a Free Tier account is normal.

## Idle reclamation and `--keepalive`

Oracle's Always Free documentation says an instance **may be reclaimed** if, over 7 days, its 95th-percentile CPU, its network and (for A1) its memory utilization all stay below 20%.

With `--keepalive`, cloud-init installs `keepalive-cpu.service` at first boot:

- On an idle machine it keeps total CPU around 30%.
- It runs in a systemd slice with the lowest weight and uses `SCHED_IDLE`, so **it gives up the CPU completely whenever anything else needs it**. In testing, other workloads were barely affected.
- To turn it off: `sudo systemctl disable --now keepalive-cpu`.

## After you get the instance

- **Opening a new port takes two changes**: the subnet's security list in the OCI Console, and the firewall on the instance. Ubuntu images use iptables and only allow port 22 by default.
- Set a small budget alert under Billing → Budgets so you hear about any charge right away.
- The instance uses your A1 allowance. To try again, terminate the old instance in the Console first.

## Troubleshooting

- **`A1 capacity unavailable` again and again**: expected. It is waiting for capacity; let it run.
- **`NotAuthenticated` / 401**: check `fingerprint`, `key_file`, `user` and `tenancy` in `~/.oci/config`.
- **"not the home region"**: set `region` in your config to the home region named in the message.
- **`LimitExceeded`**: your service limits are too low, or existing instances already use the allowance.
- **"unresolved launch"**: the previous request had an ambiguous result. Check the Console's Instances page for a new instance before touching the state file (default location `~/.local/state/oci-a1-retry/`).

## Tests

```sh
python -m unittest -v
```

The tests use mocked OCI calls. They cover the request payload, AD rotation, retry-token reuse, recovery of an accepted launch, the free-allowance checks, image and subnet selection, and the keep-alive config.

## Credits and disclaimer

The retry approach draws on [a1-hunter](https://github.com/ethereaglehq/oracle-free-tier-instance-hunter) and [oci-arm-catcher](https://github.com/deeplabua/oci-arm-catcher). This project is not affiliated with Oracle. Follow Oracle Cloud's terms of service; use at your own risk.

Released under the [MIT License](LICENSE).
