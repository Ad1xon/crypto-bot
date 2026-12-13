locals {
  name = "${var.project}-${var.environment}"

  labels = {
    project     = var.project
    environment = var.environment
    managed_by  = "terraform"
  }
}

# Installed for root; only used by the Ansible bootstrap run.
resource "hcloud_ssh_key" "deploy" {
  name       = "${local.name}-deploy"
  public_key = file(pathexpand(var.ssh_public_key_path))
  labels     = local.labels
}

# Inbound: SSH from admin CIDRs + ICMP only. Grafana/Prometheus are bound to
# 127.0.0.1 on the host and reached through an SSH tunnel, so no web port is exposed.
resource "hcloud_firewall" "bot" {
  name   = "${local.name}-fw"
  labels = local.labels

  rule {
    description = "SSH"
    direction   = "in"
    protocol    = "tcp"
    port        = "22"
    source_ips  = var.admin_cidrs
  }

  rule {
    description = "ICMP"
    direction   = "in"
    protocol    = "icmp"
    source_ips  = ["0.0.0.0/0", "::/0"]
  }
}

# Tick data outlives the server: rebuilding/replacing the VM never loses the dataset.
resource "hcloud_volume" "data" {
  name              = "${local.name}-data"
  size              = var.data_volume_size_gb
  location          = var.location
  format            = "ext4"
  delete_protection = var.enable_protection
  labels            = local.labels
}

resource "hcloud_server" "bot" {
  name               = local.name
  server_type        = var.server_type
  image              = var.image
  location           = var.location
  ssh_keys           = [hcloud_ssh_key.deploy.id]
  firewall_ids       = [hcloud_firewall.bot.id]
  backups            = var.enable_backups
  delete_protection  = var.enable_protection
  rebuild_protection = var.enable_protection
  labels             = local.labels

  public_net {
    ipv4_enabled = true
    ipv6_enabled = true
  }

  # OS config is done by Ansible (ADR-0004).
  lifecycle {
    # user_data forces replacement - keeps hosts built with the old cloud-init.
    ignore_changes = [user_data, ssh_keys, image]
  }
}

resource "hcloud_volume_attachment" "data" {
  volume_id = hcloud_volume.data.id
  server_id = hcloud_server.bot.id
  automount = false
}
