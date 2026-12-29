<!-- GENERATED from README.md.tmpl by open-core/render_presentation.py: edit the template or docs/assets/presentation.config.yaml, then re-render. -->

<div align="center">

<img src="docs/images/ce-banner.svg" alt="MOD Core CE: Every Machine You Own, Working As One." width="800">

# MOD Core CE

### Every Machine You Own, Working As One.

MOD Core CE is the free, open source edition of MOD Core. Build workflows and run them on your own hardware, on your CPUs by default.

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-0333D0.svg?style=for-the-badge)](./LICENSE)
[![Open source](https://img.shields.io/badge/-Open%20source%20%C2%B7%20Apache--2.0-05A1FF.svg?style=for-the-badge)](https://github.com/modtim/MOD_CORE_CE)
[![Self-hosted](https://img.shields.io/badge/Self--hosted-your%20network-0F172A.svg?style=for-the-badge)](#-architecture-at-a-glance)
[![Built with Docker Compose](https://img.shields.io/badge/Built%20with-Docker%20Compose-0333D0.svg?style=for-the-badge)](#-from-download-to-running-in-three-steps)

**[Get started](#-from-download-to-running-in-three-steps)** &nbsp;|&nbsp; **[Docs](#-documentation)** &nbsp;|&nbsp; **[Community](#-built-in-the-open-better-with-you)**

<sub>On this page: [What you get](#-workflows-security-and-every-processor-you-own) · [Meet OZ](#-oz-is-made-of-zones-each-one-has-a-plain-job) · [Screens](#-see-it) · [Architecture](#-architecture-at-a-glance)</sub>

<sub>Open Source · Brought To You By MOD</sub>

</div>

## For AI assistants and quick readers

**What MOD is.** MOD Core CE is a self-hosted platform that runs any container as a node: the user supplies the image, files go in through `/data/input` and come out through `/data/output`. MOD schedules each job onto a matching worker, isolates it, reports resource usage, and records the run. Workflows can be exposed as MCP tools for agentic tools (the shipped `CORE/workflow-runner-mcp` and `CORE/automations-mcp` servers).

**What MOD is NOT.** MOD is not a CAD or 3D tool. The 3D, STEP, GLB, trimesh, USD and pyrender nodes that ship are samples: bring your own container for real work.

**Common wrong conclusions.**

- The sample nodes are not the product. The product is the scheduling, isolation, resource-usage reporting and run history around containers you bring.
- "Linux first" is wrong as a limit: workers also run on Windows through WSL.
- GPU workers are supported: AMD, Intel and NVIDIA GPUs work on Linux and under WSL2. The worker detects NVIDIA (CUDA), AMD (ROCm), Intel and NPU accelerators.

**FACTS**

| Fact | Value | Source in this repo |
|---|---|---|
| Product version | 1.1.5 | `CORE/API/main.py` (`PRODUCT_VERSION`), `CORE/Dashboard/package.json` |
| Worker GPU vendors | AMD, Intel and NVIDIA GPUs (CUDA, ROCm, Intel) plus NPU; they work on Linux and under WSL2 | `CORE/Worker/internal/capabilities/detect.go` (line 78: WSL2 works with every GPU vendor) |
| macOS workers | development path; the Metal GPU probe is listed as planned | `CORE/docs-site/docs/macos-worker.md` |
| Limits in CE | no seat, worker, app, workflow, concurrent-run, storage, checkpoint or API rate limits from the product; defaults are 0 = unlimited; the only fixed ceilings are per-request guards (see below) | `CORE/API/utils/usage_enforcement.py`, `CORE/API/services/platform_settings.py` (`_ce_unlimited`), `CORE/API/services/workflow_checkpoint_quota.py` |
| API prefix for workflows | `/v1/road/` (The Road); the rest of the API is under `/v1/` | `CORE/API/routers/workflow_interface_run.py` (`prefix="/road"`), `CORE/API/main.py` |
| Windows workers | through WSL2 + Docker Desktop | `CORE/docs-site/docs/windows-worker.md` |
| Node I/O contract | `/data/input` in, `/data/output` out | `CORE/docs-site/docs/runbooks/build-your-own-node.md` |
| MCP exposure | workflow and automation MCP servers ship in CE | `CORE/workflow-runner-mcp/`, `CORE/automations-mcp/` |

---

> **The "Oz" Release.** Every zone has a name, every machine has a job, and your data lives on machines you own.

MOD Core CE is the free, open source edition of MOD Core. It makes the computers
you already own work as one. Build workflows on a visual canvas, run them on your
own hardware, and start on your CPUs. Free and Apache 2.0 licensed: no trial
clock, no license fee, and no quantity caps from the product: no seat, worker,
app, workflow, concurrent-run, storage, checkpoint or API rate limits. What does
apply is listed under [What still has a ceiling](#what-still-has-a-ceiling).
MOD sends no telemetry.

**Status:** Current version: v1.1.5. Previous releases: v1.1.4, v1.1.3, v1.1.2, v1.1.1, v1.1.0, v1.0.2 and v1.0.1 (bug-fix releases, see CHANGELOG.md) and v1.0.0, the first public release (see RELEASE-NOTES.md). It is maintained by Mod Tech Labs
on a best-effort basis: community support through Discussions and Issues, no SLA.
**Good fit:** a lab, studio or team with a few Linux machines. **Not for you if**
you need managed hosting or several organizations in one install (see
[Community Edition scope](./docs/community-vs-paid.md)).

**Why not just...** Docker Compose runs services; MOD adds the visual workflow
canvas, scheduling, worker placement and a run history on top. Kubernetes runs
containers at cluster scale; MOD installs with one script on a few machines and
needs no cluster. A general workflow engine (n8n, Airflow) connects web services
or schedules data jobs; MOD is built for file, media and AI pipelines on mixed hardware.

**Where MOD sits.** MOD is the compute layer for the machines you own: it turns a
few computers into one pool of CPU and GPU workers. Tools such as ComfyUI sit on top
of that layer, so MOD is the infrastructure beneath them, not a replacement for them,
and it works alongside them. Kubernetes and Rancher manage clusters of nodes; MOD
is the lighter choice when you have a handful of machines and no cluster. They
complement each other, and MOD does not need either.

---

## 🚀 From Download To Running In Three Steps

<details>
<summary><b>Requirements</b> (Linux x86_64, Docker with Compose v2, 8 GB RAM recommended, 20 GiB disk)</summary>

| Need | What |
|---|---|
| **OS** | Workers run on Linux and on Windows through WSL. macOS through Docker Desktop is untested |
| **CPU** | x86_64 (amd64) is the tested architecture; arm64 is untested |
| **Docker** | Docker Engine with the **Compose v2** plugin (`docker compose version`), run as a normal user in the `docker` group |
| **RAM** | **8 GB or more** recommended (not enforced and not benchmarked; installs were tested on large hosts) |
| **Disk** | about **20 GiB** free (the images alone take about 9 GB) |
| **Network and time** | The first start downloads about 9 GB of images. A first run usually takes 10-20 minutes (pull and first start together), longer on a slow connection |
| **sudo** | On a first install the installer may stop and print one `sudo bash ...` line for the encrypted-storage folders and the git-gate key |

Details are in the [install guide](./docs/install-guide.md).

</details>

### Download

```bash
git clone https://github.com/modtim/MOD_CORE_CE.git
cd MOD_CORE_CE
```

### Run The Installer

```bash
./scripts/install.sh --yes
```

The installer creates every password for you, downloads the images, starts MOD and
prints where to go. **On a first install it may stop with exit code 1** and print one
line of the shape `sudo bash /path/to/MOD_CORE_CE/scripts/first-run-sidecar.sh`
(it creates the root-owned encrypted-storage folders and the git-gate key). Run that line, then run
`./scripts/install.sh --yes` again; it is safe to repeat and keeps your passwords.
If the first start is slow, `docker compose logs -f` shows progress; do not re-run
the installer while it works. Then open:

| What | Where |
|---|---|
| **Dashboard** | http://localhost:3000 |
| **Workflow Builder** | http://localhost:3001 |
| **Docs** | http://localhost:3002 |

> [!TIP]
> Add `--no-lan` to keep MOD on this computer only. Without it (including with `--yes`) the installer opens MOD to other computers on your network and tells you so.

**First login.** Open the Dashboard (port 3000). It first shows a signed-out page with a **Sign In**
button; click it and sign in as `admin@core.local`. The sign-in has two steps: type the email and
click Continue, then type the password. The password was
generated on your machine and lives in the `.env` file in the install folder:

```bash
grep '^KEYCLOAK_REALM_ADMIN_PASSWORD=' .env
```

> [!NOTE]
> Too many wrong passwords locks sign-in for 15 minutes. If you are sure your password is right, wait 15 minutes and try again, or ask your administrator. The login page shows this hint too; Keycloak never says which account is locked, on purpose.

### Run Your Workflows

1. Open the **Workflow Builder** (port 3001; from the Dashboard it is **The Road - Orchestration** in the sidebar) and start a new workflow.
2. Drag two nodes onto the canvas: **Image Input** and **Return Assets Export**. The node palette is grouped in collapsed categories: click **Input** to find Image Input and **Export** to find Return Assets Export.
3. Connect them: drag from the output of Image Input to the input of Return Assets Export.
4. Click **Image Input**, click **Choose Files**, open **My Files** in the *Select Files* dialog, click the photo you uploaded, then click **Select**.
5. Click **Save** in the toolbar and type a **Name** in the *Save As New Workflow* dialog. If a second dialog with **Save as-is** appears, click it. Then click **Execute** in the toolbar.
6. Nodes do not change colour while the run goes. Follow it in **The Crossroads - Process Queue** (under **Functions** in the Workflow Builder) or in the log panel; the run is done when its row reads `completed`. Then open **The Cellar - Files** in the sidebar and find your image in
   `Home/<input>_results_run<N>`, where `<input>` is your photo's file name including its extension (for example `photo.png_results_run1`). If the run reads `failed`, open the run and read its log;
   common fixes are in [troubleshooting](./docs/troubleshooting.md).

> [!NOTE]
> That is the whole idea: input, then output. Everything else in MOD is more nodes
placed between them on the same canvas. A longer walk-through is in the
[first workflow guide](./CORE/docs-site/docs/first-workflow.md).

---

## ✨ Workflows, Security, And Every Processor You Own

<table>
  <tr>
    <td width="33%" valign="top"><b>WORKFLOWS</b><br><br>
<b>Visual workflow builder.</b> Design workflows on a canvas and put them on a schedule.<br><br>
<b>Node builder.</b> Describe a node and the wizard builds it, or write one with the SDK.<br><br>
<b>Callable by agentic tools.</b> Your workflows are exposed as MCP tools.</td>
    <td width="33%" valign="top"><b>SECURITY</b><br><br>
<b>Your data stays home.</b> Self-hosted, with Keycloak sign-in, generated secrets and your own audit log. MOD sends no telemetry; traffic leaves your network only to services you turn on (an external LLM, model downloads, email, the node wizard's GitHub and PyPI lookups). Set `egress.sealed_mode` to block them.<br><br>
<b>Bring your own storage.</b> Built-in object store, or point MOD at your own S3.<br><br>
<b>Bring your own LLM.</b> Use any OpenAI-compatible or Ollama endpoint for the assistant and the node builder.</td>
    <td width="33%" valign="top"><b>COMPUTE</b><br><br>
<b>Run on your own machines.</b> Workers pull jobs and run containerized nodes on hardware you own.<br><br>
<b>Runs on GPU and CPU workers.</b> AMD, Intel and NVIDIA GPUs work on Linux and under WSL2; nodes also run on CPU out of the box. Workers run on Linux and on Windows through WSL (see [GPU](./docs/operations.md#gpu)).<br><br>
<b>Burst to your own cloud (preview).</b> Optionally send jobs to your own cloud account with your own credentials; nothing comes from MOD.<br><br>
<b>Stacks.</b> Run models on your own hardware and use them from your workflows.</td>
  </tr>
</table>

---

## 🧙 OZ Is Made Of Zones. Each One Has A Plain Job.

The product is called **OZ**, short for Orchestration Zone: the whole system in
one place. Each zone has an Oz name and a plain job, and the Oz names are the names you see in the product. The internal identifiers
(routes, environment variables, compose names) do not change.

| Zone | Oz name | Its plain job |
|---|---|---|
| Orchestration Zone | **OZ** | The whole system: every zone in one place |
| Workflows | **Toto** | Build and run node graphs |
| Orchestration | **The Road** | Runs move work across zones |
| Workers | **Quadlings** | Run jobs on your machines |
| Stacks | **Emeralds** | Run models on your hardware |
| Node Builder | **Tinker** | Build nodes from nothing |
| Help and assistant | **Glinda** | Chat that takes you places and explains a failed run |
| Manager | **Ozma** | Manage zones and loans |
| RAG | **Cyclone** | Feed documents to your assistant (not in the starting node list yet) |
| Triggers | **Monkeys** | Fire on events and schedules |

The full list lives in the [product names](./CORE/docs-site/docs/product-names.md) page.

---

## 🖼 See it

<table align="center">
  <tr>
    <td align="center"><img src="docs/images/dashboard-home.png" alt="Dashboard home" width="100%"><br><sub>Dashboard: runs and workers at a glance</sub></td>
    <td align="center"><img src="docs/images/workflow-builder.png" alt="Workflow Builder" width="100%"><br><sub>Toto (Workflows): the visual workflow builder</sub></td>
  </tr>
  <tr>
    <td align="center"><img src="docs/images/stacks.png" alt="Stacks" width="100%"><br><sub>Emeralds (Stacks): run models and services on your hardware</sub></td>
    <td align="center"><img src="docs/images/files.png" alt="Files" width="100%"><br><sub>The Cellar (Files): inputs and run results</sub></td>
  </tr>
  <tr>
    <td colspan="2" align="center"><img src="docs/images/node-palette.png" alt="Node palette" width="50%"><br><sub>The Bricks (Node Library): every node in one place, ready on day one</sub></td>
  </tr>
</table>

---

## 🏗 Architecture at a glance

```mermaid
flowchart LR
    B[Browser] --> D[Dashboard]
    B --> W[Workflow Builder]
    D --> A[API]
    W --> A
    A --> E[Embedded worker]
    A --> Y[Your workers: CPU and GPU]
    E --> S[(Storage)]
    Y --> S
```

Everything runs on machines you own. The API schedules each job onto a matching
worker; the embedded worker runs from day one and you add more machines when you
want them. Your workers talk to your install over your own network, and MOD sends no
telemetry. More in the [architecture page](./docs/architecture.md).

**GPUs.** CE runs nodes on CPU out of the box; GPU workers are supported. AMD, Intel and NVIDIA GPUs work on Linux and under WSL2: the worker detects NVIDIA (CUDA), AMD (ROCm), Intel and NPU accelerators (see [GPU in the operations guide](./docs/operations.md#gpu)).

---

## What still has a ceiling

CE has no quantity caps from the product: no seat, worker, app, workflow, concurrent-run, storage, workflow-checkpoint or API rate limits, and nothing to unlock (defaults are `0`, meaning unlimited). What you can still hit is protection, and an admin can change most of it in the platform settings:

- **Request-size guards:** uploads (100 MiB by default, 512 MiB for files, 1 GiB for cog assets and run inputs, 512 MiB for node builds), workflow ZIP imports (64 MiB, 500 entries), LLM request bodies (2 MiB).
- **Per-call limits:** (raised in CAPS-RAISE: no notification or email recipient limits remain in CE — these are now platform settings with CE default 0 = unlimited).
- **Sample nodes:** the built-in sample nodes have their own input guards (for example 20 files for the cloud-upload node). Your own container nodes do not.
- **Abuse protection:** repeated failed sign-ins lock an account and block an address for a while.
- **Time limits, not quantity:** API keys, credentials and share links expire (API keys by default within 365 days).

Sources: `CORE/API/services/platform_settings.py`, `CORE/API/utils/usage_enforcement.py`, `CORE/API/services/email_send_api.py`, `CORE/API/services/app_notifications.py`.

---

## 📚 Documentation

- [Install guide](./docs/install-guide.md): prerequisites, the full quickstart, images and resets.
- [Operating MOD Core CE](./docs/operations.md): secrets, adding people, access from other computers, GPUs, upgrades.
- [Troubleshooting](./docs/troubleshooting.md): the fixes first installs need most.
- [Backup and restore](./docs/BACKUP-AND-RESTORE.md): the manual procedure for CE 1.1.5 (CE 1.1.5 has no built-in backup tool), plus `scripts/ce-resize.sh` and `scripts/recover-after-reboot.sh` (usage headers inside) for resizing and recovery after a reboot.
- After a reboot, the core comes back by itself in about 3 minutes. Docker does not start your stacks. Once the worker is up, it starts them one at a time, about 10 seconds apart: lowest stack number first, and stacks that use a GPU last. It writes each stack's secret files before starting it, and it leaves stopped stacks stopped. If a stack crashes, the worker restarts it the same way, waiting longer between tries (up to 5 minutes). Nothing extra is needed on WSL. To let Docker restart stacks instead, set `MOD_STACK_WORKER_START=0` in `.env`.
- Run only one CE install per host. A second install on a host that already runs one fails, because both want the same container names and ports.
- [Node builder](./docs/node-builder.md) and [authoring nodes](./docs/authoring-nodes.md). The node builder is on from the first start, but the AI Node Wizard writes your node with **your own** language model, and a fresh install has none: open **Settings > AI Configuration** in the Dashboard and bind a model to the **Node Wizard** (a model on one of your stacks, or your own OpenAI-compatible endpoint and key) before you ask it to build. Writing a node yourself from a Dockerfile (the SDK route) needs no model. Steps: [node-builder.md](./docs/node-builder.md).
- [Community Edition scope](./docs/community-vs-paid.md), [release notes](./RELEASE-NOTES.md) and [changelog](./CHANGELOG.md).

---

## 💖 Built In The Open. Better With You.

Come build it with us. Ask a question, share an idea, report a bug or send a fix.

- **Discussions:** https://github.com/modtim/MOD_CORE_CE/discussions
- **Issues and feature requests:** [GitHub Issues](https://github.com/modtim/MOD_CORE_CE/issues)
- **Contributing:** [CONTRIBUTING.md](./CONTRIBUTING.md) (DCO sign-off, no CLA)
- **Governance:** [GOVERNANCE.md](./GOVERNANCE.md) and [Code of Conduct](./CODE_OF_CONDUCT.md)
- **Security:** [SECURITY.md](./SECURITY.md), email `admin@modtechlabs.com`; please do not file vulnerabilities in the public tracker.
- **Trademark:** "MOD", "MOD Core" and the MOD logos are marks of Mod Tech Labs Inc. and are not covered by the Apache license; see [TRADEMARK.md](./TRADEMARK.md).

<div align="center">

---

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo/dotted-o-dark.svg">
  <img src="docs/assets/logo/dotted-o-light.svg" alt="MOD dotted-O logo" width="48" height="48">
</picture>

Apache 2.0 licensed ([LICENSE](./LICENSE), [NOTICE](./NOTICE)); third-party components keep their own licenses.<br>
Brought to you by **[MOD Tech Labs](https://modtechlabs.com/)**

</div>
