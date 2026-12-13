# ADR-0004: Terraform provisions, Ansible configures

- **Status:** Accepted (supersedes the cloud-init part of [ADR-0003](./0003-hetzner-terraform-infrastructure.md))
- **Date:** 2026-11-29

## Context

ADR-0003 used Terraform for both the Hetzner resources and the OS setup: `hcloud_server.user_data`
rendered a cloud-init template that hardened SSH, created swap, mounted the data volume, installed
Docker via `curl get.docker.com | sh` and `git clone`d the repository. In practice this had several
problems:

- **Changes reached only new servers.** cloud-init runs once, on first boot. `user_data` also
  forces a new server, so it was listed in `lifecycle.ignore_changes`. That meant editing the
  template had no effect on the running host: a new sshd rule or Docker setting needed a
  hand-run SSH session (drift) or a full VM replacement (downtime, tick-data gap).
- **It wasn't idempotent.** `runcmd` appends to `/etc/fstab` and pipes a remote script into
  `sh`. Running it a second time is undefined, so no one could safely re-apply it.
- **Problems surfaced late.** A typo in cloud-init doesn't fail `terraform apply`. It shows up
  minutes later in `/var/log/cloud-init-output.log` on a server Terraform already considers
  healthy.
- **Infrastructure and releases were mixed.** Releases (`deploy.yml`) ran `git fetch` on a
  server-side checkout that cloud-init had created, so app deploys depended on how the VM was
  first booted.

## Decision

Split responsibilities by lifecycle:

| Layer | Tool | Owns | Changes |
|-------|------|------|---------|
| Infrastructure | Terraform (`infra/terraform`) | `hcloud_server`, `hcloud_firewall`, `hcloud_ssh_key`, `hcloud_volume` + attachment | Rarely; can replace resources |
| OS + application | Ansible (`ansible/site.yml`) | packages, deploy user, sshd hardening, fail2ban, swap, volume mount, Docker, compose files, monitoring config, `.env`, stack lifecycle | Any time; converges in place |

- Terraform has no `user_data`, provisioners or scripts. Its outputs (`server_ipv4`,
  `data_volume_device`, `ansible_inventory`) are the only interface to Ansible.
- `user_data` stays in `ignore_changes` so hosts built with the old template are not replaced.
- The first run uses `-e ansible_user=root` (the only key Hetzner installs). The SSH lockdown
  play runs last, so the same playbook creates `deploy` and then disables root login. Every
  later run connects as `deploy`.
- Docker comes from the signed apt repository (`deb822_repository`), not `get.docker.com`.
- The server only gets what it runs: `docker-compose.yml`, `monitoring/`, `.env`, the
  webhook secret. There is no git checkout on the host.
- Releases (`deploy.yml`) run `site.yml --tags app -e image_tag=...`, which uses the same code
  path as a manual deploy. `docker compose up --wait` replaces the hand-written health loop.
- Secrets are copied from the operator's working tree with `no_log`. They never enter
  Terraform state, and CI never needs them: the playbook fails if `.env` is missing on the
  host, and never overwrites the host's copy when none exists locally.

## Consequences

**Benefits**

- **Changes apply in place.** Editing sshd, Docker or compose config is a `make
  ansible-converge` against the running host. VM replacement is only needed for actual
  infrastructure changes (server type, location, image).
- **Safe re-runs.** Every task is idempotent: a second run on an unchanged host reports
  `changed=0`, apart from apt upgrades and image pulls. The playbook can therefore also
  repair drift.
- **Clearer CI/CD.** `terraform plan/apply` (infra, manual) and `ansible-playbook --tags
  app` (release, gated by GitHub environment approval) are separate pipelines with separate
  blast radii. CI lints both (`terraform validate`, `ansible-lint --profile production`).
- **Problems surface at once.** A failing task stops the run with the host and task named,
  instead of a silent cloud-init log entry.

**Trade-offs**

- **A second tool.** Operators need Ansible and its collections (`ansible-galaxy collection
  install -r requirements.yml`). On Windows it runs only under WSL or in CI; there is no native
  Windows control node.
- **Provisioning is two steps.** `terraform apply` alone no longer gives a working host;
  `make ansible-bootstrap` must follow. The VM is briefly reachable with root key-only auth
  (passwords are disabled by Hetzner when an SSH key is set) until the bootstrap finishes.
- **Ansible is push-based with no state.** Ansible doesn't remember what it created. Removing a
  task doesn't remove its effect from the host, and files deleted from `monitoring/` linger on
  the server until removed manually.
- **Hosts built by the old cloud-init** keep `/opt/crypto-quant/.git` and the cloud-init
  sudoers entry. Both are harmless. The legacy `99-hardening.conf` and `docker.list` are
  removed by the playbook.

## Alternatives considered

- **Keep cloud-init, add `null_resource` + `remote-exec` for changes.** This brings
  imperative, non-idempotent scripts into Terraform state, and makes `terraform apply`
  responsible for app releases.
- **Packer-baked images.** Gives immutable hosts but requires an image pipeline and VM
  replacement for every config change. That's overkill for a single host, and replacing the
  VM interrupts data collection.
