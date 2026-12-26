<!-- Badges are static shields.io URLs so they render with no repository configuration.
     When CI genuinely exists, swap the status badge for a workflow badge
     (…/actions/workflows/ci.yml/badge.svg) and add coverage — but only once the
     smoke suite below actually runs in CI. The prototype warning is the honest signal today. -->

# gen_studio

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-1.0.0-blue.svg)](gen_studio.py)
[![Status: prototype](https://img.shields.io/badge/status-prototype-orange.svg)](#-prototype--not-production-software)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org)
[![Platform](https://img.shields.io/badge/platform-linux%20%7C%20windows%20%7C%20macos-lightgrey.svg)](#requirements)
[![Dependencies: stdlib](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen.svg)](#requirements)
[![GUI: tkinter](https://img.shields.io/badge/GUI-tkinter-informational.svg)](#gui-walkthrough)
[![Archive format](https://img.shields.io/badge/format-genbackup%2Fv1-blueviolet.svg)](#the-genbackupv1-archive)
[![Media writer: elevated](https://img.shields.io/badge/media%20writer-elevated-critical.svg)](#the-gen_media-boundary)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](#contributing)

**Save the life you built. Print the system you want.**

The user-facing cockpit of the LOWL software-printing pipeline. `gen_studio` runs on the
machine you already own — Linux, Windows, or macOS — captures what matters, preserves it to a
fast incremental backup, translates it toward a new operating-system model, and drives the
`gen_*` factory to manufacture a tailored OS for the machine you choose.

By **Anthony Matarazzo** · (c) 2026 · MIT

---

> ## ⚠️ Prototype — not production software
>
> `gen_studio` is a **working prototype and reference implementation**. It has **not** been
> through hardware-matrix testing, failure-mode analysis, security review, data-loss
> qualification, or release engineering.
>
> **The `media write` command erases block devices.** A defect in device selection, unmounting,
> or verification can destroy data irrecoverably. Do not point it at any disk you cannot afford
> to lose, and never at a system or boot disk.
>
> **Do not deploy this to medical, industrial, automotive, financial, aviation, or any safety-
> or compliance-regulated system.** Those deployments require certification work this repository
> does not provide. See [Corporate publishing](#corporate-publishing--production-readiness).
>
> Every claim in this README is scoped to what the code actually does. Where a capability is
> delegated, staged, or not yet implemented, it says so.

---

## Table of contents

- [What it does](#what-it-does)
- [Why](#why)
- [The factory chain](#the-factory-chain)
- [Requirements](#requirements)
- [Install](#install)
- [Quick start](#quick-start)
- [The genbackup/v1 archive](#the-genbackupv1-archive)
- [Privacy: collected vs. never collected](#privacy-collected-vs-never-collected)
- [Translation model](#translation-model)
- [Target selection and photographs](#target-selection-and-photographs)
- [Sessions and resume](#sessions-and-resume)
- [Server protocol](#server-protocol)
- [The gen_media boundary](#the-gen_media-boundary)
- [Command reference](#command-reference)
- [GUI walkthrough](#gui-walkthrough)
- [Security model](#security-model)
- [Exit codes and diagnostics](#exit-codes-and-diagnostics)
- [Honest boundaries](#honest-boundaries)
- [Testing status](#testing-status)
- [Repository layout](#repository-layout)
- [Roadmap](#roadmap)
- [Corporate publishing / production readiness](#corporate-publishing--production-readiness)
- [Contributing](#contributing)
- [License](#license)
- [Acknowledgements](#acknowledgements)

---

## What it does

`gen_studio.py` is a single-file Python application — CLI **and** tkinter GUI — that walks a
user through eight stages:

```
Inspect → Collect → Preserve → Translate → Define → Create → Media → Restore
   │         │          │           │          │        │        │        │
 hardware  files,     CAS backup  path/app/  system   factory  bootable  apply to
 report    bookmarks, (USB/net,   bookmark/  .yaml    (local   USB       new OS
           menus,     incremental, menu      emit     or       (elevated,
           software,  ETA)        translation         server)  verified)
           accounts)
```

Concretely, it:

- **Inspects** the host into a `genreport/v1` record (CPU, memory, storage bus, GPU, board) using
  native OS facilities on each platform.
- **Inventories** the user's digital life: data directories with sizes, browser bookmarks
  (Chrome/Edge/Firefox/Safari), desktop menus and launchers, installed software titles, and
  account **references**.
- **Preserves** selected data to a `genbackup/v1` archive — content-addressed 1 MiB chunks,
  fast compression (zstd → gzip fallback), rolling ETA, incremental updates, point-in-time
  snapshots, and full read-back verification.
- **Translates** the inventory into a `genmigration/v1` plan: path mapping, bookmark
  normalization, menu → cppux-desktop targets, software dispositions, account re-provisioning.
- **Defines** a `genkernel/v1.3` system definition plus a hardware fingerprint and migration
  plan, ready for `gen_kernel`.
- **Creates** by orchestrating `gen_kernel.py` / `gen_package.py` locally, or submitting to a
  factory server.
- **Writes** a bootable USB through the isolated, elevated, rail-guarded `gen_media` module.
- **Restores** the preserved data onto a new-OS root and emits first-boot account metadata.

### Three invariants

1. **The build host is never a tailoring source.** The target is explicitly selected
   (`this_machine` or `another_machine`); the host's own hardware never leaks into a build.
2. **Protected OS secret stores are never read.** Windows DPAPI, macOS Keychain, and
   libsecret/gnome-keyring are off-limits. Accounts are captured as references with first-boot
   re-provision instructions.
3. **Block-device writes live only in `gen_media`.** `gen_kernel` and `gen_package` remain pure;
   the studio's media module is the single, elevated, confirm-gated place a disk is opened for
   writing.

---

## Why

Operating-system migration is the missing half of software printing. A factory can manufacture
a tailored OS, but a person will not adopt it if doing so means losing their documents,
bookmarks, menus, applications, and accounts. `gen_studio` makes migration **declarative,
incremental, and reversible**: the old machine is captured without touching its secrets, the
data is preserved in an updatable archive written by a known writer, and the translation into
the new model is an editable plan — not a silent best-effort copy.

---

## The factory chain

`gen_studio` is the cockpit. It does not reimplement its siblings — it drives them.

| Repository | Role | Studio stage |
|---|---|---|
| **gen_studio** _(this repo)_ | capture, preserve, translate, define, cockpit | all |
| gen_kernel | OS build orchestrator | Create |
| gen_package | installer / ISO / appliance / VM images | Create |
| gen_profile | report → fingerprint YAML | Inspect / Define |
| gen_inspector | native cross-OS hardware probe | Inspect (staged) |
| gen_data_component | YAML → C++ service components | Define (staged) |
| genetic_cipher (gcgen) | sealed components, encryption pipeline | Define (staged) |
| gen_desktop / cppux | desktop styler, interface runtime | Translate / Define |
| lowl | LOWL systems language | Create (via gen_kernel) |
| gen_webserver | publication, server intake | Create (server) |

---

## Requirements

**Required**

| Component | Minimum | Notes |
|---|---|---|
| Python | 3.9 | single-file application |
| tkinter | bundled with CPython | GUI only; CLI works headless |
| OS | Linux, Windows 10+, macOS 11+ | discovery and media paths are per-OS |

**Optional / feature-scoped**

| Component | Enables |
|---|---|
| `zstd` | fast compression (otherwise gzip-1, stdlib) |
| PyYAML | YAML emission in `define` (otherwise JSON, which gen_kernel also parses) |
| `lsblk`, `lspci`, DMI | richer Linux inspection and media enumeration |
| `system_profiler`, `diskutil` | macOS inspection and media |
| PowerShell / `winget` | Windows inspection, software inventory, media enumeration |
| `dpkg-query` / `rpm` / `flatpak` / `brew` | software inventory |
| gen_kernel.py, gen_package.py | offline Create stage |
| root / Administrator | `media write` only |

Run `doctor` to see exactly what is present.

---

## Install

```bash
git clone https://github.com/amatarazzoconsulting/gen_studio.git
cd gen_studio
python3 gen_studio.py doctor
```

No build step, no package installation. State lives in the work directory
(`./.gen_studio` for CLI, `~/.gen_studio` or `$GEN_STUDIO_WORK` for the GUI) and in the
backup destination you choose.

---

## Quick start

**Run the smoke suite first — before any real data or any device:**

```bash
python3 gen_studio.py doctor
python3 gen_studio.py inspect   -o genreport.json
python3 gen_studio.py inventory -o inventory.json
python3 gen_studio.py backup ./testbackup --dirs Documents --note "smoke"
python3 gen_studio.py verify ./testbackup          # must print: verify: OK
python3 gen_studio.py translate --output plan.json
python3 gen_studio.py define --name test
python3 gen_studio.py media list                   # read-only, safe
```

**Then the GUI:**

```bash
python3 gen_studio.py            # no subcommand launches the GUI
python3 gen_studio.py gui        # explicit
```

**Full CLI flow:**

```bash
python3 gen_studio.py backup /mnt/usb/lowl-backup --identity ant-001 --name "Anthony's workstation"
python3 gen_studio.py translate --inventory inventory.json --output plan.json --target-user anthony
python3 gen_studio.py define --name anthony-workstation --work .gen_studio
python3 gen_studio.py media list
sudo python3 gen_studio.py media write --image build/out/lowl.iso \
     --device /dev/sdX --confirm-device /dev/sdX --yes
python3 gen_studio.py restore /mnt/usb/lowl-backup plan.json /mnt/newroot
```

---

## The genbackup/v1 archive

Designed to be **updated incrementally by a known writer**. Any future tool reads `BACKUP.ID`
before touching anything.

```
<dest>/lowl-backup-<identity>/
├── BACKUP.ID            ← magic, writer, format, codec, CAS scheme, timestamps
├── manifest.sqlite      ← files / chunks / snapshots / snapshot_files
├── cas/<xx>/<sha256>    ← content-addressed compressed 1 MiB chunks
├── snapshots/<id>.json  ← point-in-time history
└── meta/
    ├── genreport.json   ← hardware profile
    ├── accounts.json    ← references only, never secrets
    ├── software.json    ← titles, versions, install source
    ├── bookmarks.json   ← normalized bookmark tree
    └── menus.json       ← normalized launchers
```

```
GENBACKUP/1
writer: gen_studio 1.0.0
format: genbackup/v1
identity: {"id": "ant-001", "name": "Anthony's workstation"}
compression: zstd-3
cas: sha256-chunk-1MiB
encryption: none
created: 2026-12-27T00:00:00Z
updated: 2026-12-27T00:00:00Z
```

- **Incremental:** unchanged files (size + mtime) are skipped; changed files re-chunk; chunks
  are deduplicated by SHA-256 across the whole archive and across updates.
- **Codecs:** `zstd-3` when the `zstd` binary is present, else `gzip-1` (stdlib). The codec is
  recorded per chunk and in `BACKUP.ID`.
- **ETA:** a rolling EWMA of throughput drives a phase-aware remaining-time estimate.
- **Snapshots:** each backup run records a point-in-time file list.
- **Verification:** `verify` re-reads every chunk, checks its hash, and reconstructs each file
  hash. `restore` writes files back with recorded permissions.
- **Encryption:** the header currently records `none`; gcgen-sealed chunks are staged
  (see [Honest boundaries](#honest-boundaries)).

---

## Privacy: collected vs. never collected

| Category | Captured | Never touched | New-OS result |
|---|---|---|---|
| OS user | name, home path | password hashes, DPAPI/Keychain | account slot + first-boot provisioning |
| Browser | bookmarks, profile presence | stored passwords, cookies | bookmark import + account ref |
| Git | name, email, public keys | private keys | public-key install + vault ref |
| SSH | `*.pub` files | private keys | public-key install |
| Cloud sync | provider, local path | OAuth/sync tokens | connection point + vault ref |
| Software | title, version, source | license keys (unless user exports) | reinstall plan |
| Files | user-selected directories | anything excluded | restored verbatim |

`accounts.json` is a list of `{provider, username, auth_method, vault_ref, reprovision}` —
the same reference discipline as the factory's `vault://` model. Secrets enter the new OS at
first boot, never in the archive.

---

## Translation model

`translate` emits a `genmigration/v1` plan:

- **path_map** — `C:\Users\X\Documents`, `/Users/X/Documents`, `/home/X/Documents` →
  `/home/<target-user>/Documents`, with case-collision detection.
- **bookmarks** — normalized `{browser, folder, name, url}` records.
- **menus** — `.desktop` / `.app` / `.lnk` → `{name, exec, target: cppux-desktop}`.
- **software** — per-title `{disposition, placement, footprint_mb}`; defaults are
  `reinstall` / `local_native` (AI footprint recommendation is server-side, staged).
- **accounts** — reference records carried through unchanged.
- **collisions** — flagged, never silently merged.

The plan is JSON and is meant to be **edited before commit**.

---

## Target selection and photographs

The target is explicit: `this_machine` or `another_machine`, identified by inspector report,
service tag, photograph, or catalog pick. Uploading a machine photograph stores it under the
work directory and records a `pending_ai_review` proposal. **No inference is performed in this
build**; the vision/OCR lane and its human approval gate are staged. A photograph never
auto-sets `-march` or any build parameter.

---

## Sessions and resume

`session.json` records `{session_id, phase, server_job_id, server_url, created, updated}`.
The `session_id` is the resume code. Relaunching the GUI shows the active session and phase;
`session show` prints it. Because the backup is content-addressed and the server upload is
chunk-resumable, quitting mid-transfer is safe.

---

## Server protocol

The studio ships a **client** for the factory server. It expects these endpoints:

| Method | Path | Purpose |
|---|---|---|
| HEAD | `/chunk/<sha256>` | resume: does the server already have this chunk? |
| POST | `/chunk/<sha256>` | upload one compressed chunk |
| POST | `/backup/manifest` | upload the file index |
| POST | `/job/submit` | submit a definition, returns `{job_id}` |
| GET | `/job/<id>/status` | poll job state |

Requests carry an `X-Identity` header. **The server itself is not in this repository.**
TLS certificate pinning and gcgen request signing are staged.

---

## The gen_media boundary

`media write` is the **only** code path in the suite that opens a block device for writing.
It is isolated, elevated, and rail-guarded:

| Rail | Behavior |
|---|---|
| Enumeration | only removable/USB disks are listed; system/boot disks refused |
| Confirmation | `--device` must equal `--confirm-device`; `--yes` required |
| Capacity | image must exist; device must be enumerated |
| Elevation | Linux/macOS require root; Windows requires an elevated helper |
| Unmount | Linux unmounts partitions; macOS `diskutil unmountDisk` → `/dev/rdiskN` |
| Write | raw image write + `fsync` |
| Verify | read-back SHA-256 of the written image compared to the source |

```bash
python3 gen_studio.py media list
sudo python3 gen_studio.py media write --image lowl.iso \
     --device /dev/sdX --confirm-device /dev/sdX --yes
```

**Per-OS status:** Linux and macOS are implemented with the rails above. **Windows returns
`E807`** and performs no write — a locked-volume elevated helper is a separate slice.
Partition-level boot-flag inspection (ESP GUID, `BOOTX64.EFI`) is staged; current verification
is whole-image SHA-256.

---

## Command reference

| Command | Purpose |
|---|---|
| `doctor` | probe OS, tools, tkinter |
| `inspect -o OUT` | emit `genreport/v1` |
| `inventory -o OUT` | emit bookmarks/menus/software/accounts/dirs |
| `backup DEST` | create or update a `genbackup/v1` archive |
| `verify ARCHIVE` | full chunk + file hash verification |
| `translate` | emit `genmigration/v1` plan |
| `define` | emit system.yaml + fingerprint + migration plan |
| `media list` | enumerate removable USB devices (read-only) |
| `media write` | elevated, confirmed, verified bootable USB write |
| `restore ARC PLAN TARGET` | apply backup + metadata to a new-OS root |
| `session show\|save` | inspect or update the resumable session |
| `gui` | launch the tkinter cockpit (default when no subcommand) |

**`backup` flags:** `--work DIR` · `--codec auto|zstd-3|gzip-1|none` · `--dirs A,B` ·
`--exclude REGEX,…` (default `\.cache,node_modules,\.git/`) · `--note TEXT` ·
`--identity ID` · `--name NAME`

**`media write` flags:** `--image FILE` · `--device DEV` · `--confirm-device DEV` · `--yes`

---

## GUI walkthrough

Eight tabs, each a thin shell over the same engines the CLI uses; long operations run on
background threads with a progress bar and ETA in the status line.

1. **Inspect** — capture hardware; upload a machine photograph.
2. **Collect** — inventory the machine; per-directory sizes.
3. **Preserve** — choose a destination; start/update the backup with live progress.
4. **Translate** — build and review the migration plan.
5. **Define** — name the system; emit the definition.
6. **Create** — run the factory offline, or submit to a server URL.
7. **Media** — list USB devices; write a bootable USB after an erase confirmation dialog.
8. **Restore** — apply an archive + plan onto a new-OS root.

---

## Security model

- **Secrets:** protected stores are never opened; accounts are references; the archive carries
  no credentials.
- **Identity:** reports and backups carry an identity id + name; server requests carry
  `X-Identity`.
- **Integrity:** every chunk is SHA-256 addressed; `verify` reconstructs file hashes; media
  writes are read-back verified.
- **Isolation:** block writes exist only in `gen_media`, behind enumeration, confirmation,
  elevation, and refusal of boot/system disks.
- **Photographs:** stored as pending proposals; no automatic inference; approval gate staged.

---

## Exit codes and diagnostics

| Code | Meaning |
|:-:|---|
| `0` | success |
| `1` | validation failure |
| `2` | usage error |
| `4` | compile/link failure |
| `6` | asset failure |
| `7` | acquisition/server failure |
| `8` | image/media failure |
| `10` | missing dependency |

Diagnostic codes: `E6xx` archive/asset · `E7xx` acquisition/server · `E8xx` media/image.

| Code | Meaning |
|---|---|
| `E601` | not a genbackup archive |
| `E602` | file not present in archive |
| `E701` | chunk upload failed |
| `E702` | manifest upload failed |
| `E703` | job submit failed |
| `E801` | image not found |
| `E802` | device confirmation mismatch |
| `E803` | device not an enumerated removable USB |
| `E804` | refusing a boot/system disk |
| `E805` | destructive write requires `--yes` |
| `E806` | media write requires root |
| `E807` | Windows raw write requires the elevated helper |

---

## Honest boundaries

| Area | Reality |
|---|---|
| **Windows media write** | returns `E807`; no write is performed. The locked-volume elevated helper is not shipped. |
| **Server** | client protocol only; the factory server endpoints are not in this repo. |
| **AI photo / service tag** | stored `pending_ai_review` proposal; no inference, no OCR, no catalog lookup in this build. |
| **Backup encryption** | header records `none`; gcgen-sealed chunks are staged. |
| **CPU features** | taken from OS reporting (`/proc/cpuinfo`, sysctl, CIM); the native-CPUID `gen_inspector` is a separate slice. |
| **Software footprint** | dispositions default to `reinstall`/`local_native`; AI placement/footprint recommendation is server-side, staged. |
| **Restore mapping** | top-directory-based; a known no-op loop in the first pass is slated for removal; per-file semantic mapping is staged. |
| **Boot-flag verification** | whole-image SHA-256 only; ESP GUID / `BOOTX64.EFI` inspection staged. |
| **TLS pinning / signing** | server client uses default TLS; pinning and gcgen request signing staged. |
| **Safari bookmarks** | best-effort `plutil` JSON conversion; not validated across macOS versions. |
| **Execution** | this build was written without an execution pass; run the smoke suite before trusting it. |

---

## Testing status

| Component | Status |
|---|---|
| Backup create / incremental / verify round-trip | **Not validated** — smoke suite provided |
| Bookmark / menu / software / account discovery | **Not validated** across OS matrix |
| genreport inspection | **Not validated** across OS matrix |
| Translation plan | **Not validated** |
| Definition emission → gen_kernel consumption | **Not validated** |
| media list | **Not validated** across USB controllers |
| media write + read-back verify | **Not validated** on physical devices |
| Server upload / submit / status | **Not validated** against a live server |
| GUI | **Not validated** on all three platforms |
| Failure injection / recovery | **Not tested** |

Assume everything is untested until you have tested it yourself.

---

## Repository layout

```
gen_studio/
├── gen_studio.py        # the cockpit (single file: engines + CLI + GUI)
├── README.md
├── LICENSE              # MIT
├── docs/
│   ├── genbackup-v1.md  # archive contract (planned)
│   ├── genmigration-v1.md
│   └── genreport-v1.md
├── tests/
│   └── smoke.sh         # the smoke suite above (planned)
└── examples/
    └── migration-plan.json
```

---

## Roadmap

| Slice | Deliverable |
|---|---|
| **S1** | backup engine + archive contract, proven by the smoke suite |
| **S2** | discovery across the OS matrix; golden-sample fixtures |
| **S3** | translation engines + editable plan UI |
| **S4** | studio shell + inspector + target selection + photo upload |
| **S5** | resumable session + server submit + watch-status re-entry |
| **S6** | Define tab: desktop tailoring, encryption, connections, components |
| **S7** | `gen_media` elevated helper for Windows; boot-flag verification |
| **S8** | server software-footprint / client-cloud placement + AI approval workflow |
| **S9** | bootloader tailoring + LOWL greeting (graphics, then sound) |
| **S10** | restore engine + first-boot provisioning; cppux native UI |

---

## Corporate publishing / production readiness

Before any organisation ships a migration built on this prototype, the following must exist.
None of it is implemented here.

**Data-loss qualification**
- A USB-controller and filesystem qualification matrix for `media write`
- Destructive-write failure injection: wrong device, pulled cable, power loss, full disk
- Independent read-back verification on physical media across platforms

**Privacy and consent**
- A documented consent flow enumerating exactly what is collected and uploaded
- Retention and deletion policy for reports, photographs, and backups
- GDPR/CCPA-style data-subject handling for identity-bearing artifacts

**Key custody and signing**
- Backup encryption keys held in a vault/HSM, never in the archive
- Code signing for Windows/macOS installers and the elevated helper
- gcgen sealing of chunks and server requests, with revocation procedures

**Quality assurance**
- OS-matrix testing of discovery, inspection, GUI, and restore
- Fuzzing of the archive reader, translation plan, and server client
- Reproducible backup/restore round-trips verified bit-for-bit

**Compliance and legal**
- Licence audit of bundled and discovered software metadata
- Export-control review for the cryptographic components
- Recorded third-party licence acceptance per migrated image

**Sector certification** (only where applicable)
- Medical, automotive, industrial, aviation, and payment deployments each require a formal
  qualification programme this repository does not provide and cannot substitute for.

---

## Contributing

Contributions are welcome, particularly:

1. **OS-matrix reports** — run the smoke suite on Linux, Windows, and macOS and report results.
2. **Discovery fixtures** — golden bookmark/menu/software samples per OS and version.
3. **Media-writer safety** — device-enumeration edge cases, unmount failures, verification gaps.
4. **Failure-mode coverage** — what breaks, and how it should fail cleanly.
5. **Documentation corrections** — especially anywhere this README overstates what is implemented.

Please keep the CLI surface, exit codes, and diagnostic codes stable within a major version.
Never introduce a silent fallback for a missing dependency, and never weaken the `gen_media`
rails or the secret-store boundary.

---

## License

MIT — see [LICENSE](LICENSE). Sibling projects carry their own licences;
`GenContainerWithTransform` is GPL-3.0-or-later — review linking boundaries before redistribution.

---

## Acknowledgements

Built on Python and tkinter. Compression uses zstd or the stdlib gzip fallback. Hardware
inspection uses the native facilities of each operating system. Part of the LOWL
software-printing pipeline: **lowl** · **gen_kernel** · **gen_package** · **gen_desktop** ·
**gen_data_component** · **genetic_cipher**.

---

_Save the life you built. Print the system you want._
```
