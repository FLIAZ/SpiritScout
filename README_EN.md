<div align="center">

# SpiritScout · 灵枢

**A multi-agent security testing workbench for vulnerability research, CTFs, AWDP, and agent competitions**

Assign tasks in your browser, let agents collaborate, and inspect their progress, evidence, and artifacts.

**[简体中文](README.md) · English**

[![Version](https://img.shields.io/badge/version-v0.22.0-2563eb?style=flat-square)](CHANGELOG.md) [![Python](https://img.shields.io/badge/Python-3.11--3.14-3776ab?style=flat-square)](pyproject.toml) [![CI](https://github.com/FLIAZ/SpiritScout/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/FLIAZ/SpiritScout/actions/workflows/ci.yml) [![License](https://img.shields.io/badge/license-Apache--2.0-16a34a?style=flat-square)](LICENSE)

[Interface preview](#interface-preview) · [Quick start](#quick-start) · [Capabilities and modes](#capabilities-and-modes) · [Architecture](#architecture) · [Deployment guide (中文)](docs/部署与配置.md) · [Contributing (中文)](CONTRIBUTING.md)

</div>

> **Maintenance status**: The author stopped maintaining SpiritScout v1 on **December 3, 2026**, and moved development to v2. Version 2 is closed source and is not currently available to the public. It may be made public someday; no date or commitment has been set.

> For authorized targets and competitions. See the scope, approval, and usage notes below and the [security policy (中文)](SECURITY.md).

## Interface preview

Actual interface with local demo data. Click an image to enlarge.

**Task entry**

[![Task entry](docs/images/screenshots/task-entry.png)](docs/images/screenshots/task-entry.png)

<details>
<summary>Browse all interface screenshots</summary>

<table>
<tr>
<td width="33%" align="center" valign="top"><a href="docs/images/screenshots/task-entry.png"><img src="docs/images/screenshots/task-entry.png" alt="Task entry" width="100%"></a><br><b>Task entry</b></td>
</tr>
<tr>
<td width="33%" align="center" valign="top">
<a href="docs/images/screenshots/dashboard.png"><img src="docs/images/screenshots/dashboard.png" alt="Dashboard" width="100%"></a><br>
<b>Dashboard</b>
</td>
<td width="33%" align="center" valign="top">
<a href="docs/images/screenshots/session-workbench.png"><img src="docs/images/screenshots/session-workbench.png" alt="Conversation" width="100%"></a><br>
<b>Conversation</b>
</td>
<td width="33%" align="center" valign="top">
<a href="docs/images/screenshots/exploration-graph.png"><img src="docs/images/screenshots/exploration-graph.png" alt="Exploration" width="100%"></a><br>
<b>Exploration</b>
</td>
</tr>
<tr>
<td width="33%" align="center" valign="top">
<a href="docs/images/screenshots/agent-team.png"><img src="docs/images/screenshots/agent-team.png" alt="Agent teams" width="100%"></a><br>
<b>Agent teams</b>
</td>
<td width="33%" align="center" valign="top">
<a href="docs/images/screenshots/model-settings.png"><img src="docs/images/screenshots/model-settings.png" alt="Models" width="100%"></a><br>
<b>Models</b>
</td>
<td width="33%" align="center" valign="top">
<a href="docs/images/screenshots/mcp-tools.png"><img src="docs/images/screenshots/mcp-tools.png" alt="MCP tools" width="100%"></a><br>
<b>MCP tools</b>
</td>
</tr>
<tr>
<td width="33%" align="center" valign="top">
<a href="docs/images/screenshots/skills.png"><img src="docs/images/screenshots/skills.png" alt="Skills" width="100%"></a><br>
<b>Skills</b>
</td>
<td width="33%" align="center" valign="top">
<a href="docs/images/screenshots/projects.png"><img src="docs/images/screenshots/projects.png" alt="Projects" width="100%"></a><br>
<b>Projects</b>
</td>
<td width="33%" align="center" valign="top">
<a href="docs/images/screenshots/experience.png"><img src="docs/images/screenshots/experience.png" alt="Experience" width="100%"></a><br>
<b>Experience</b>
</td>
</tr>
<tr>
<td width="33%" align="center" valign="top">
<a href="docs/images/screenshots/assets.png"><img src="docs/images/screenshots/assets.png" alt="Assets" width="100%"></a><br>
<b>Assets</b>
</td>
<td width="33%" align="center" valign="top">
<a href="docs/images/screenshots/vulnerabilities.png"><img src="docs/images/screenshots/vulnerabilities.png" alt="Vulnerabilities" width="100%"></a><br>
<b>Vulnerabilities</b>
</td>
<td width="33%" align="center" valign="top">
<a href="docs/images/screenshots/ctf-writeup.png"><img src="docs/images/screenshots/ctf-writeup.png" alt="CTF write-ups" width="100%"></a><br>
<b>CTF write-ups</b>
</td>
</tr>
<tr>
<td width="33%" align="center" valign="top">
<a href="docs/images/screenshots/background-tasks.png"><img src="docs/images/screenshots/background-tasks.png" alt="Background tasks" width="100%"></a><br>
<b>Background tasks</b>
</td>
<td width="33%" align="center" valign="top">
<a href="docs/images/screenshots/deliverables.png"><img src="docs/images/screenshots/deliverables.png" alt="Archives and files" width="100%"></a><br>
<b>Archives and files</b>
</td>
<td width="33%" align="center" valign="top">
<a href="docs/images/screenshots/proxy-pool.png"><img src="docs/images/screenshots/proxy-pool.png" alt="Proxy pool" width="100%"></a><br>
<b>Proxy pool</b>
</td>
</tr>
<tr>
<td width="33%" align="center" valign="top"><a href="docs/images/screenshots/asset-collection.png"><img src="docs/images/screenshots/asset-collection.png" alt="Asset collection" width="100%"></a><br><b>Asset collection</b></td>
<td width="33%" align="center" valign="top"><a href="docs/images/screenshots/asset-intelligence.png"><img src="docs/images/screenshots/asset-intelligence.png" alt="Asset intelligence" width="100%"></a><br><b>Asset intelligence</b></td>
<td width="33%" align="center" valign="top"><a href="docs/images/screenshots/system-resources.png"><img src="docs/images/screenshots/system-resources.png" alt="System resources" width="100%"></a><br><b>System resources</b></td>
</tr>
</table>

</details>

## Capabilities and modes

The console supports English and Simplified Chinese. Switch languages at the bottom of the sidebar or on the sign-in page; your browser remembers the selection.
UI translations are bundled locally. Conversation content, user configuration, skill descriptions, and evidence remain in their original language.

| Mode | Use cases | Collaboration and approval |
| --- | --- | --- |
| **SRC** | Authorized asset analysis, vulnerability reproduction, and penetration testing reports | Supports user clarification and manual browser takeover; dangerous operations require approval each time |
| **CTF** | Web, Pwn, reverse engineering, cryptography, and Misc challenges | Sub-agents in the standard deployment; one persistent executor in lightweight mode; tool operations are pre-authorized and audited |
| **AWDP patching** | Local source review, minimal fixes, and patch delivery | A dedicated entry in the lightweight console; preserve normal functionality and validate patch artifacts against original paths |
| **Agent competition** | Platform-hosted competitions, multi-challenge scheduling, and collection of completed results | Plans from user-provided rules and runs unattended; does not ask the user questions or search the public web |

SRC refers to security response center / bug bounty workflows.

| Capability | What it provides |
| --- | --- |
| Agent teams | A lead agent decomposes tasks; sub-agents branch into different approaches, share findings, and use models assigned by role |
| Execution workbench | Inspect tasks, approaches, tool results, and evidence; search loaded history, use a reading outline, and chat independently with sub-agents |
| Asset collection | Collect, verify, and export project assets, then select targets for an SRC session |
| Runtime visibility | Inspect host and application resources, archived background commands, and usage and outcomes by time range |
| Projects and artifacts | Persist assets and sessions; independently reproduce SRC vulnerability candidates with the verifier agent, Jianzhen, and generate reports or write-ups |
| Browser and tools | Connect MCP servers, Skills, and shell/Python sandboxes; SRC and CTF execution agents can run offline CyberChef recipes and reuse complete byte outputs; manage MCP and Skill cards with status groups, combined filters, and switches; SRC can reuse authenticated browser sessions and let users handle CAPTCHAs |
| CVE intelligence | Local official CVE List snapshots, incremental updates and offline search; on-demand NVD, KEV, EPSS and OSV queries plus local Nuclei template links. Intelligence remains separate from reproduced findings. See [setup (中文)](docs/部署与配置.md#cve-情报库). |
| Models and usage | Configure providers, teams, and models; inspect estimated costs, tokens, and input cache usage reported by endpoints |

Skill management uses cards with separate enabled/disabled groups, combined category/source/date filters, green switches, and deletion. Open a card to browse its folders, preview and edit rendered Markdown, with draft protection and version-checked saves. Multiple ZIP and TAR archives can be imported directly; RAR / 7z requires system libarchive. See [management and import details (中文)](docs/部署与配置.md#skill-目录与文件浏览).
Main and child agents can discover Skills, load SKILL.md in full, and read supporting files on demand. Conversation traces show actual reads, while retained content is reused without duplicate injection.

### Highlight: AWDP with small local models through Ollama

**A patching workflow for limited-VRAM machines and disconnected competitions.** SpiritScout provides a separate lightweight CTF / AWDP mode: a local model analyzes challenges, runs tools, edits source files, and delivers downloadable patch artifacts through `submit_fix`, without a cloud-model API.

- **One persistent executor:** a continuous tool loop handles the current goal without lead-agent planning, supervision, or specialist dispatch. Native Ollama tool calls and a shared inference slot reduce extra calls and contention for VRAM.
- **Small-model context handling:** long histories are organized by complete tool exchanges, preserving authorization, rules, and current evidence; originals remain available through paginated reads. Repeated failures and identical observations feed an evidence review so the model can reconsider its next action.
- **Competition artifacts:** preserve original relative paths and validate tar.gz format, file manifests, and actual byte changes; reject traversal, links, and cross-challenge paths. Artifact validation does not prove a vulnerability is fixed or that a competition platform accepted the submission; functional and security regression evidence is still needed.
- **Separate deployment:** lightweight configuration, model assignments, and sessions stay separate from the standard deployment. The default profile targets `qwen3.5:9b` on 16GB RAM / 8GB VRAM; speed and repair quality depend on the challenge, model, and hardware.

Prepare project dependencies, a running Ollama instance, downloaded weights, and required tools, then start:

```bash
./launch.sh start --offline
```

Ollama and llama.cpp use this same entry point and share the lightweight workspace and session history. Select the backend in the model configuration.

The console defaults to `http://127.0.0.1:8001`. Select **AWDP patching**, upload the challenge source, and describe the repair requirements. See [Ollama lightweight setup (中文)](docs/Ollama轻量配置.md) for preparation, parameters, and archive requirements, and [design rationale and related work (中文)](docs/06-创新点与技术思想.md) for the engineering choices.

<details>
<summary>Historical benchmark · tsecbench (2026-10-23)</summary>

The original run used DeepSeek v4.1 Flash. Included for reference.

<img width="1606" height="838" alt="Historical tsecbench benchmark results" src="https://github.com/user-attachments/assets/f5cea640-aa57-40d2-9d21-919960aadd64" />

</details>

## Quick start

**For Windows, we recommend running from source inside WSL2. For Linux, we recommend running directly from source.** The project is developed from source, which makes configuration, tool installation, and troubleshooting easier to follow. Docker remains an option for users with an existing Docker setup or a preference for container-managed dependencies.

### Deploy with an Agent

On the computer where you want to install SpiritScout, open a coding agent that can edit files and run terminal commands, then send it the prompt below. If you already have a local checkout, open that directory in the agent. When choosing WSL2, have the agent run installation commands inside the WSL Linux environment.

```text
Help me deploy SpiritScout. Repository: https://github.com/FLIAZ/SpiritScout.git
First read AGENTS.md and AGENTINSTALL.md in the repository root; retrieve these guides first if there is no local checkout.
Check the operating system, CPU architecture, dependencies, ports, and existing configuration, then confirm the installation method. Follow any choice I have already made.
Recommend a source installation inside WSL2 on Windows, or directly on Linux. Offer Docker and Linux packages as alternatives.
For WSL2, keep the project, virtual environment, and data under /home. Check any existing checkout before using it, preserve configuration, and do not reuse a Windows .venv.
If there is no checkout, clone into the installation directory in the selected runtime environment.
Confirm whether I want the standard multi-agent deployment or a lightweight local-model deployment, and whether I need remote access or the interactive SRC browser.
Install using my chosen method, preserve existing configuration and data, and troubleshoot errors using the guide.
When finished, provide the access URL, start and stop commands, configuration and data locations, and a list of checks that passed or remain unverified.
```

See the [Agent installation guide (中文)](AGENTINSTALL.md) for environment checks, installation steps, and troubleshooting. Enter model API keys in the local console after deployment.

### Run from source on Linux / WSL2 · Recommended

Requires Python 3.11–3.14, Git, and bubblewrap. The commands below are for a new installation. Inspect and reuse existing checkouts and compatible virtual environments; preserve configuration and data before upgrading.

**Prepare WSL2 on Windows**

In PowerShell, list installed distributions and check that the selected distribution has `VERSION` set to `2`:

```powershell
wsl --list --verbose
```

If no distribution is installed, use `wsl --list --online` to find available names, then install one from an administrator PowerShell window, for example `wsl --install -d Ubuntu-24.04`. Restart if prompted, create a Linux user, and open that distribution's terminal. See the [Agent installation guide (中文)](AGENTINSTALL.md#4-源码安装推荐) for WSL1 conversion and troubleshooting, and [Microsoft's installation instructions](https://learn.microsoft.com/en-us/windows/wsl/install) for WSL requirements. Linux users can continue directly below.

**Run the following commands in a Linux / WSL2 terminal**

On Debian / Ubuntu, install the base dependencies and check that the system Python is 3.11 or newer:

```bash
sudo apt update
sudo apt install git python3 python3-venv bubblewrap
/usr/bin/python3 --version
```

On Fedora, use `sudo dnf install git python3 python3-pip bubblewrap`. If the system Python is too old, install a suitable version before creating the virtual environment.

Keep the project, `.venv`, and `.spiritscout/` in the Linux file system, for example `~/projects/SpiritScout`. In WSL2, avoid `/mnt/c` and `/mnt/d`, and do not reuse a Windows virtual environment. See [Microsoft's file storage recommendations](https://learn.microsoft.com/en-us/windows/wsl/filesystems).

```bash
mkdir -p ~/projects
cd ~/projects
git clone https://github.com/FLIAZ/SpiritScout.git
cd SpiritScout
./install.sh
./launch.sh
```

`install.sh` creates or reuses `.venv`, installs and checks core dependencies, and creates missing configuration files. Existing configuration and data are preserved.

Visit <http://127.0.0.1:8000>; WSL2 users can open it in their Windows browser. Press `Ctrl+C` to stop, or use `./launch.sh --port 8100` to change the port. To enable login, first run `python3 deploy.py init` to create administrator credentials; this command does not start Docker. Configure administrator credentials and HTTPS separately for remote access.

Browser tools additionally require Node.js 22+ and Chromium/Chrome; CyberChef requires Node.js 24–26. See the [Agent installation guide (中文)](AGENTINSTALL.md) for the CTF toolkit, MCP setup, sandbox checks, and connecting from WSL to a model service on Windows. After the console starts, verify the shell/Python, model, and browser tools you intend to use.

<details>
<summary>Native Windows: for the console and MCP only</summary>

Native Windows requires Python 3.11–3.14 and does not provide the project's Linux shell/Python sandbox. Use the WSL2 deployment above when you need the complete tool execution environment.

Run in PowerShell from the repository root:

```powershell
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install -e .
if (-not (Test-Path configs/system.yaml)) { Copy-Item configs/system.example.yaml configs/system.yaml }
if (-not (Test-Path configs/models.yaml)) { Set-Content -Path configs/models.yaml -Value "providers: []`nmodels: []" -Encoding utf8 }
.\launch.ps1
```

Visit <http://127.0.0.1:8000> and press `Ctrl+C` to stop. Pass arguments to `launch.ps1`. Windows and WSL must use separate virtual environments.

</details>

You can also create the environment from `uv.lock` with `uv sync`, then run `./launch.sh` (or `launch.ps1` on native Windows). See [standalone executables (中文)](docs/部署与配置.md#免安装可执行文件) for packaging.

### Docker deployment · Optional

Suitable for users with an existing Docker setup, a preference for consistent dependencies, or multiple independent instances. Requires **Linux container mode** and **Docker Compose 2.20+**. Use Docker Desktop on Windows or Docker Engine on Linux. Full validation on macOS/ARM64 has not been completed.

```bash
git clone https://github.com/FLIAZ/SpiritScout.git
cd SpiritScout
python deploy.py up
```

On Windows, you can replace `python` with `py -3`; on Linux/macOS, use `python3` where needed.
The first run creates `.env`, generates a random administrator password, builds the image, and waits for the service to become healthy.

| Entry point | Address and notes |
| --- | --- |
| **Console** | <http://127.0.0.1:10010>; find the username and password in the project's `.env` |
| **SRC browser** | Run `python deploy.py up --browser`, then visit <http://127.0.0.1:10011>; uses the same credentials as the console |

```bash
python deploy.py status   # Show service status
python deploy.py logs     # Follow logs
python deploy.py down     # Stop services and retain data volumes
```

The image includes Chromium and bubblewrap. To include the optional CTF toolkit, set `INSTALL_TOOLKIT=1` in `.env` and rebuild.
By default, deployment uses the source code in the image and separate data volumes. When upgrading a legacy bind-mount deployment, stop services and migrate first; do not delete data volumes directly.

### Docker Compose deployment

<details>
<summary>Expand instructions</summary>

Copy `.env.example` to `.env`, set an administrator username and a strong password, then start:

```bash
docker compose up -d --build --wait
```

For source development overrides, administrator recovery, reverse proxies, data migration, and backups, see [Deployment and configuration (中文)](docs/部署与配置.md).

</details>

### Configure models and start a task

1. On the Models page (模型), add the provider URL, API key, and model ID.
2. On the Teams page (编队), assign models to Lingshu and each sub-agent. Changes save automatically; you can also apply one model to all configurable roles. New assignments take effect for new tasks.
3. Return to the home page, select SRC, CTF, or agent competition, enter the target and rules, attach any files, and click Start (开始执行).

CTF categories, challenge details, and multiple-answer settings share one form. Use the task input for additional instructions or existing ideas. SRC sessions can use selected project assets and prioritize edge assets, core assets, or a balanced approach.

In SRC or standard CTF sessions, open the live panel and select a sub-agent to start an independent side chat. Referencing a source task is optional. The traffic page browses saved interactions; select SRC egress when creating the session. See the [console guide (中文)](docs/控制台使用.md) for navigation, asset collection, side chats, background archives, and dashboard behavior.

Use **Clean storage (清理存储)** in the sidebar or session details to inspect sessions sorted by disk usage, compact the database, and remove download caches. Cleanup runs only after confirmation and preserves conversations, results, and the latest recovery chain. Cold archive and restore are not included.

The round button beside the composer pauses or continues the current task when the draft is empty, and sends when a message or attachment is ready. Pause preserves the running task; **End task** is under **More actions**.

Type `/` in the composer to filter Agent commands. Use ↑↓ to select, Tab or Enter to complete, then Enter to run. Main task sessions support `/compact` (condense context), `/status` (task and compaction status), `/pause`, `/resume`, `/model`, `/files` (deliverables), `/report` (existing report), and `/help`. Compaction runs once per context before its next model call without an extra model request. It preserves user statements, current authorization, the latest four execution replies, and original history; short histories may stay unchanged. Paused or ended tasks are not restarted. Commands do not accept attachments or extra arguments; prefix literal slash text with `//`. The home composer supports `/help` and `/model`; other commands require an open task session.

The model button to the left of Send selects a model for this session. **Auto** follows the team configuration. Provider and model identities remain distinct, selections persist with the session, and changes affect subsequent calls without interrupting an in-flight response or overriding explicitly assigned sub-agent models. Choose Auto to clear the session override.

The session's **Experience** tab shows extracted observations and truthful extraction outcomes; stopped sessions can request another background extraction. **Experience extraction** can find character-similarity candidates, preview and confirm a non-destructive merge, and restore originals. Original entries, quality states and provenance are retained. Character similarity is not semantic equivalence; overlong drafts are rejected rather than truncated.

**Usage** aggregates shared and session ledgers by provider and model, identifying unpriced calls and incomplete usage. **Notifications** can alert you to confirmed outcomes and pending questions while the browser page remains open. If system notifications are unavailable, it falls back to in-page messages; it does not push notifications after the browser closes.

The user selects the task mode. Assets from a project's history are not automatically authorized targets for the current task.
CTF and agent competition modes use a separate headless browser for each session. SRC can connect to an existing browser or enable a manual takeover window.

**Does the model connectivity check pass, but tasks fail immediately?** The connectivity check only asks for an `ok` reply; it does not exercise a complete streaming tool request. The project pins compatible LiteLLM/MCP versions. Rebuild the image after updating dependencies, and do not upgrade LiteLLM alone. See [Model calls and dependency compatibility (中文)](docs/部署与配置.md#模型调用与依赖兼容).

## Architecture

![SpiritScout architecture: task scheduling, sub-agents, and shared modules (Chinese labels)](docs/images/architecture.svg)

The lead agent adjusts its plan based on the task and execution results. Sub-agents share facts through a blackboard and an attempt ledger.
The model gateway handles provider protocols, streaming, and usage accounting. The tool layer handles permissions, mode-specific approvals, sandboxing, and auditing.

The topology shows persistent blackboard facts, evidence, and user-rule references, with edges only for explicit citations. Execution steps and tool receipts remain in session history; file paths are evidence attached to facts rather than standalone artifact nodes. Rules stay on the blackboard and are read on demand through versioned, paginated `blackboard_read` calls. Execution agents share evidence-backed facts through `blackboard_write`. Runtime provenance links agents, stages, and tool executions; evidence states distinguish unresolved sources, observations, supported records, independent verification, conflicts, and expired dependencies. Identical stateless read calls can share in-flight results or short-lived cache entries, isolated by identity and environment. Independent verification always executes again. See the [architecture overview (中文)](docs/02-架构总览与项目结构.md) for the module layout.

## Data and usage boundaries

- **Storage:** Native deployments use `.spiritscout/`; Docker uses configuration and data volumes, plus an optional browser profile volume.
- **Credentials:** API keys are encrypted in the workspace. Back up both the encryption key and database. Do not publish real cookies, HAR files, or raw audit records.
- **Costs:** Connected providers charge for model calls and paid searches. Dashboard costs are estimates; provider invoices are authoritative.
- **Scope and approval:** The model maintains the testing scope from the user's instructions and subsequent replies. Dangerous SRC operations require approval each time; CTF and agent competition tool operations are pre-authorized and audited. The sandbox does not deterministically enforce target scope.
- **Caching and baselines:** Cache hits come from endpoint-reported usage. Failed, cancelled, and unknown usage are recorded separately. See [Cache optimization and testing (中文)](docs/05-核心算法与技术实现.md#稳定前缀与测试修复0122) for read-only baseline reports and real comparison methods.

## Documentation and contributing

Agent competition mode preserves unfinished instances across investigation stages. Deferring dispatch, cancelling running work, and releasing an instance are explicit model decisions; elapsed time alone does not force a switch.

Current code version: **v0.22.0**. See [Version management (中文)](CONTRIBUTING.md#版本管理) for the single source of truth, increment rules, and historical version notes.

Follow the [Agent working rules](AGENTS.md): keep changes in the same batch under one version, and obtain explicit user approval before changing the version or pushing to a remote.
`ctfy-docker/` and `tsecbench-docker/` are local validation projects for the maintainer, are excluded from the repository, and are not required for contributors.

This README is available in English and [Simplified Chinese](README.md). The detailed documentation, contribution guide, changelog, and security policy linked below are currently in Chinese. The architecture diagram also retains its original Chinese labels.

| Topic | Start here |
| --- | --- |
| Installation, models, browsers, migration, and backups | [Deployment and configuration](docs/部署与配置.md) |
| Architecture, execution flow, and code locations | [Documentation index](docs/README.md) |
| Bug fixes and new features | [Contribution guide](CONTRIBUTING.md) · [Agent working conventions](AGENTS.md) |
| Version changes and compatibility fixes | [Changelog](CHANGELOG.md) |
| Privately reporting vulnerabilities in SpiritScout itself | [Security policy](SECURITY.md) |

## License and terms of use

The project code is licensed under the [Apache License 2.0](LICENSE). Referenced knowledge bases, Skills, and external tools retain their respective licenses.

<details>
<summary>Legal disclaimer and usage requirements</summary>

### 1. Purpose

This project (the “tool”) is an open-source technical tool for cybersecurity research, authorized security testing, and internal organizational risk assessment.

All features are intended for legally authorized testing to improve defenses, support responsible vulnerability management, and advance security research.

### 2. Authorization requirements

Users must obtain lawful written authorization for the target system before testing.

Scanning, probing, penetration testing, data collection, traffic analysis, and automated testing without authorization or beyond its scope are prohibited for:

- Any unauthorized public internet system
- Critical information infrastructure, including finance, energy, government, telecommunications, and transportation
- Any business system belonging to a third-party organization, individual, or public cloud
- Any information system for which testing is prohibited by law or regulation

Unauthorized testing is unlawful, and users bear full legal responsibility for their actions.

### 3. Prohibited misuse

Users agree:

1. Not to use the tool for illegal intrusion, unauthorized control, data theft, traffic attacks, vulnerability abuse, or other criminal activity.
2. Not to use it for illicit commercial operations, malicious destruction, unauthorized mass scanning, or online harassment.
3. Not to bypass or compromise built-in safety restrictions or allowlist/blocklist risk controls for illegal purposes.
4. Not to endanger national cybersecurity, disrupt public order, or infringe the lawful rights of others.

### 4. Responsibility and disclaimer

1. The authors, maintainers, and contributors provide publicly available technical code and research implementations only. They do not participate in, knowingly support, or assist third-party illegal use and disclaim joint criminal, administrative, or civil liability for consequences of misuse.
2. The tool is technically neutral and intended for lawful use. Any unlawful operation is the user's independent action and is unrelated to the authors.

### 5. Compliance obligations

By using the tool, users acknowledge that they:

- Understand the Cybersecurity Law of the People's Republic of China
- Understand the relevant provisions of Articles 285 and 286 of the Criminal Law of the People's Republic of China
- Have the lawful qualifications or authorization required for cybersecurity testing
- Voluntarily assume all usage risks and legal consequences

### 6. Response to misuse

The project team reserves the right to:

- Close the repository, stop distribution, or update risk controls
- Report, record, and preserve evidence of malicious misuse
- Refuse technical answers, guidance, updates, or assistance for illegal use

### 7. Final statement

Illegal misuse is strictly prohibited. Individuals engaging in unlawful use bear full legal responsibility, independently of the development, maintenance, and contributor teams.

</details>

## Acknowledgements

<details>
<summary>Knowledge bases, reference projects, MCP servers, and Skill sources</summary>

### Knowledge base sources

- [PayloadsAllTheThings](https://github.com/swisskyrepo/PayloadsAllTheThings) (MIT)
- [NoorQureshi/security-skills](https://github.com/NoorQureshi/security-skills) (MIT)

### Reference projects

- [carlospolop/HackTricks](https://github.com/carlospolop/HackTricks) (CC BY-NC-SA)
- [OWASP WSTG](https://github.com/OWASP/wstg) (CC BY-SA-4.0)
- [GTFOBins](https://github.com/GTFOBins/GTFOBins.github.io) (GPL-3.0)
- [VoltAgent/awesome-agent-skills](https://github.com/VoltAgent/awesome-agent-skills) (MIT)
- ARTEX

### MCP servers used by the project

Project configurations and examples reference the following MCP servers. Your local configuration determines which are enabled.

| MCP | License | Purpose |
| --- | --- | --- |
| [ida-pro-mcp](https://github.com/mrexodia/ida-pro-mcp) | Custom | Reverse engineering: decompilation, cross-references, function and type lookup (headless idalib) |
| [yakit](https://github.com/yaklang/yakit) | Custom | Web testing: encoding/decoding, HTTP traffic, fuzzing, fingerprinting, ports, and deserialization |
| [playwright-mcp](https://github.com/microsoft/playwright-mcp) | Apache-2.0 | Browser automation: JS-rendered DOM, clicks, forms, and screenshots |
| pentester-mcp | Custom | Penetration testing tools: nmap, nuclei, sqlmap, ffuf, impacket, and hydra |
| burp-mcp | Custom | Web vulnerability scanning and fuzzing (official PortSwigger extension) |
| shodan-mcp | MIT | Asset intelligence (outbound requests to a third-party service) |
| virustotal-mcp | MIT | File and domain intelligence (official VirusTotal-hosted endpoint) |

### Skill sources

- [obra/superpowers](https://github.com/obra/superpowers)
- [anthropics/skills](https://github.com/anthropics/skills)
- [VoltAgent/awesome-agent-skills](https://github.com/VoltAgent/awesome-agent-skills)

</details>

### Community contributors

- [@BProbie](https://github.com/BProbie): documentation formatting fixes
- [@k1ne](https://github.com/k1ne7): cross-platform compatibility
- [@neko](https://github.com/neko-11451): login page visual improvements

## contact
- atroot.fliaz@gmail.com

## Star History

<a href="https://www.star-history.com/?repos=fliaz%2Fspiritscout&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=fliaz/spiritscout&type=date&theme=dark&legend=top-left" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=fliaz/spiritscout&type=date&legend=top-left" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=fliaz/spiritscout&type=date&legend=top-left" />
 </picture>
</a>
