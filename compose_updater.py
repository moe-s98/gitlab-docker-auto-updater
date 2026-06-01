#!/usr/bin/env python3
"""
compose-updater — safe, config-driven docker-compose service updater.

Originally built for GitLab CE (where a botched upgrade can corrupt a DB);
works for any service with a Docker Hub-style registry source, a
docker-compose deployment, and a healthcheck.

  - Reads a YAML config (service identity, version policy, hooks, notify)
  - Queries Docker Hub for available tags
  - Picks the next target version (respects required-stop policy)
  - Runs pre-update hooks (backup)
  - Edits the compose file's image tag
  - docker compose pull && docker compose up -d
  - Waits for healthy (configurable: docker / http / command)
  - Runs post-update hooks (migrations check, smoke tests)
  - Rolls back on any failure
  - Emails / webhooks a report

USAGE
  compose_updater.py <config.yaml> [--dry-run] [--force-version X.Y.Z]
                                   [--skip-backup] [--check-only]

See examples/ for sample configs (gitlab-ce, postgres, nginx, ...).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import smtplib
import subprocess
import sys
import time
import traceback
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from glob import glob
from pathlib import Path
from typing import Any, Optional

try:
    import requests
except ImportError:
    sys.exit("ERROR: `requests` is required. Install with: pip install requests")

try:
    import yaml
except ImportError:
    sys.exit("ERROR: `pyyaml` is required. Install with: pip install pyyaml")


# ─────────────────────────────────────────────────────────────────────────────
#  Config: load + env-var substitution
# ─────────────────────────────────────────────────────────────────────────────

_ENV_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)(?::-([^}]*))?\}")


def _expand_env(value: Any) -> Any:
    """Recursively expand ${VAR} and ${VAR:-default} in strings."""
    if isinstance(value, str):
        def repl(m: re.Match) -> str:
            name, default = m.group(1), m.group(2)
            return os.environ.get(name, default if default is not None else "")
        return _ENV_RE.sub(repl, value)
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    return value


def load_config(path: str) -> dict:
    with open(path) as f:
        raw = yaml.safe_load(f)
    if not isinstance(raw, dict):
        raise ValueError(f"Top-level YAML in {path} must be a mapping")
    cfg = _expand_env(raw)

    # Validate required fields, set defaults
    svc = cfg.setdefault("service", {})
    for k in ("name", "container_name", "image", "compose_file"):
        if not svc.get(k):
            raise ValueError(f"service.{k} is required in {path}")
    svc.setdefault("compose_dir", str(Path(svc["compose_file"]).parent))

    cfg.setdefault("upgrade_policy", {}).setdefault(
        "tag_pattern", r"^(\d+)\.(\d+)\.(\d+)$"
    )
    cfg["upgrade_policy"].setdefault("tag_template", "{0}.{1}.{2}")
    cfg["upgrade_policy"].setdefault("same_major_only", False)
    cfg["upgrade_policy"].setdefault("required_stops", {})
    cfg["upgrade_policy"].setdefault("block_majors", False)

    cfg.setdefault("disk", {}).setdefault("min_free_gb", 10)
    cfg["disk"].setdefault("check_path", "/")

    cfg.setdefault("healthcheck", {}).setdefault("type", "docker")
    cfg["healthcheck"].setdefault("timeout", 900)
    cfg["healthcheck"].setdefault("poll_interval", 30)

    cfg.setdefault("pre_update", [])
    cfg.setdefault("post_update", [])
    cfg.setdefault("backup_files", [])
    cfg.setdefault("companion_images", [])
    cfg.setdefault("notifications", [])

    cfg.setdefault("log_dir", f"/var/log/compose-updater/{svc['name']}")
    cfg.setdefault("max_log_files", 10)
    cfg.setdefault("lock_file", f"/tmp/compose-updater-{svc['name']}.lock")
    cfg.setdefault("state_file", f"/tmp/compose-updater-{svc['name']}-state.json")

    return cfg


# ─────────────────────────────────────────────────────────────────────────────
#  Run-report (collected throughout the run, rendered into the email)
# ─────────────────────────────────────────────────────────────────────────────

class Report:
    """Per-step run report. Rendered into the email at the end."""

    def __init__(self, service_name: str) -> None:
        self.service_name = service_name
        self.started_at = datetime.now().isoformat()
        self.finished_at: Optional[str] = None
        self.status = "running"
        self.current_version: Optional[str] = None
        self.target_version: Optional[str] = None
        self.upgrade_path: list[str] = []
        self.steps: list[dict] = []
        self.errors: list[dict] = []
        self.backup_files: list[str] = []
        self.duration_seconds = 0
        self._start = time.time()

    def add_step(self, name: str, status: str, detail: str = "") -> None:
        entry = {
            "step": name, "status": status, "detail": detail,
            "time": datetime.now().isoformat(),
        }
        self.steps.append(entry)

    def add_error(self, name: str, detail: str) -> None:
        self.errors.append({"step": name, "detail": detail})

    def finalize(self) -> None:
        self.duration_seconds = int(time.time() - self._start)
        self.finished_at = datetime.now().isoformat()


# ─────────────────────────────────────────────────────────────────────────────
#  Updater
# ─────────────────────────────────────────────────────────────────────────────

class Updater:
    def __init__(self, cfg: dict, *, dry_run: bool = False,
                 force_version: Optional[str] = None,
                 skip_backup: bool = False) -> None:
        self.cfg = cfg
        self.dry_run = dry_run
        self.force_version = force_version
        self.skip_backup = skip_backup

        self.svc = cfg["service"]
        self.policy = cfg["upgrade_policy"]
        self.timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        # Logging
        os.makedirs(cfg["log_dir"], exist_ok=True)
        log_file = os.path.join(cfg["log_dir"], f"update_{self.timestamp}.log")
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(message)s",
            handlers=[logging.FileHandler(log_file), logging.StreamHandler(sys.stdout)],
        )
        self.log = logging.getLogger(self.svc["name"])
        self.log_file = log_file

        self.report = Report(self.svc["name"])

    # ── Logging helpers ─────────────────────────────────────────────────────
    def step(self, name: str, status: str = "OK", detail: str = "") -> None:
        icon = {"OK": "✅", "FAIL": "❌"}.get(status, "⚠️ ")
        self.log.info(f"{icon}  {name}" + (f" — {detail}" if detail else ""))
        self.report.add_step(name, status, detail)

    def fail(self, name: str, detail: str = "") -> None:
        self.step(name, "FAIL", detail)
        self.report.add_error(name, detail)

    def warn(self, name: str, detail: str = "") -> None:
        self.step(name, "WARN", detail)

    # ── Shell ───────────────────────────────────────────────────────────────
    def run(self, cmd: str, *, cwd: Optional[str] = None,
            timeout: int = 300) -> tuple[int, str, str]:
        if self.dry_run:
            self.log.info(f"   [dry-run] would run: {cmd}")
            return 0, "", ""
        result = subprocess.run(
            cmd, shell=True, capture_output=True, text=True,
            cwd=cwd or self.svc["compose_dir"], timeout=timeout,
        )
        return result.returncode, result.stdout.strip(), result.stderr.strip()

    # ── Lock + state ────────────────────────────────────────────────────────
    def acquire_lock(self) -> bool:
        lock = self.cfg["lock_file"]
        if os.path.exists(lock):
            try:
                with open(lock) as f:
                    info = json.load(f)
                os.kill(info.get("pid", -1), 0)
                self.log.error(f"Another updater is running (PID {info['pid']})")
                return False
            except (OSError, ValueError, json.JSONDecodeError):
                self.warn("Stale lock", "Previous run was interrupted; rolling back")
                self._rollback("interrupted_run")
                os.remove(lock)
        with open(lock, "w") as f:
            json.dump({"pid": os.getpid(),
                       "started_at": datetime.now().isoformat()}, f)
        return True

    def release_lock(self) -> None:
        try:
            os.remove(self.cfg["lock_file"])
        except FileNotFoundError:
            pass

    def save_state(self, state: dict) -> None:
        with open(self.cfg["state_file"], "w") as f:
            json.dump(state, f, indent=2)

    def load_state(self) -> dict:
        try:
            with open(self.cfg["state_file"]) as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    def clear_state(self) -> None:
        try:
            os.remove(self.cfg["state_file"])
        except FileNotFoundError:
            pass

    # ── Disk space ──────────────────────────────────────────────────────────
    def check_disk(self) -> tuple[bool, float]:
        stat = shutil.disk_usage(self.cfg["disk"]["check_path"])
        free_gb = stat.free / (1024 ** 3)
        used_gb = stat.used / (1024 ** 3)
        total_gb = stat.total / (1024 ** 3)
        self.log.info(
            f"Disk: {used_gb:.1f}GB used / {total_gb:.1f}GB total / {free_gb:.1f}GB free"
        )
        min_free = self.cfg["disk"]["min_free_gb"]
        if free_gb < min_free:
            self.fail("Disk space check",
                      f"Only {free_gb:.1f}GB free — need {min_free}GB minimum")
            return False, free_gb
        self.step("Disk space check", "OK", f"{free_gb:.1f}GB free")
        return True, free_gb

    # ── Registry: Docker Hub ────────────────────────────────────────────────
    def fetch_tags(self, image: str, pages: int = 5) -> list[str]:
        tags: list[dict] = []
        url = (f"https://hub.docker.com/v2/repositories/{image}/tags"
               f"?page_size=100&ordering=last_updated")
        for _ in range(pages):
            if not url:
                break
            try:
                r = requests.get(url, timeout=15)
                r.raise_for_status()
                data = r.json()
                tags.extend(data.get("results", []))
                url = data.get("next")
            except Exception as e:
                self.log.warning(f"Docker Hub API error for {image}: {e}")
                break
        return [t["name"] for t in tags]

    def parse_version(self, tag: str, pattern: str) -> Optional[tuple[int, ...]]:
        m = re.match(pattern, tag)
        if not m:
            return None
        try:
            return tuple(int(x) for x in m.groups())
        except ValueError:
            return None

    def available_versions(self, image: str, pattern: str) -> list[tuple]:
        tags = self.fetch_tags(image)
        return sorted({v for t in tags if (v := self.parse_version(t, pattern))})

    def latest_patch_for_minor(self, versions: list[tuple], major: int,
                                minor: int) -> Optional[int]:
        patches = [v[2] for v in versions if v[0] == major and v[1] == minor]
        return max(patches) if patches else None

    # ── Compose file: read/write image tag ──────────────────────────────────
    def read_compose(self) -> str:
        with open(self.svc["compose_file"]) as f:
            return f.read()

    def write_compose(self, content: str) -> str:
        bak = f"{self.svc['compose_file']}.bak.{self.timestamp}"
        shutil.copy2(self.svc["compose_file"], bak)
        with open(self.svc["compose_file"], "w") as f:
            f.write(content)
        return bak

    def restore_compose(self, bak: str) -> bool:
        if bak and os.path.exists(bak):
            shutil.copy2(bak, self.svc["compose_file"])
            self.log.info(f"Restored compose from {bak}")
            return True
        return False

    def current_version(self, content: str) -> Optional[tuple]:
        # Find `image: <image>:<tag>` for our service image
        pattern = (rf"{re.escape(self.svc['image'])}:"
                   r"([^\s]+)")
        m = re.search(pattern, content)
        if not m:
            return None
        return self.parse_version(m.group(1), self.policy["tag_pattern"])

    def update_compose_image(self, content: str, image: str,
                              new_tag: str) -> str:
        # Replace `image: <image>:<old_tag>` with `image: <image>:<new_tag>`
        pattern = rf"{re.escape(image)}:[^\s]+"
        return re.sub(pattern, f"{image}:{new_tag}", content)

    def format_tag(self, version: tuple) -> str:
        return self.policy["tag_template"].format(*version)

    # ── Upgrade path planning ───────────────────────────────────────────────
    def upgrade_path(self, current: tuple, target: tuple,
                      available: list[tuple]) -> list[tuple]:
        if current >= target:
            return []
        cur_maj, cur_min = current[0], current[1]
        tgt_maj, tgt_min = target[0], target[1]
        path: list[tuple] = []

        stops_dict: dict[int, list[int]] = self.policy["required_stops"] or {}
        # Normalize keys to int (YAML may parse as int already, but be defensive)
        stops_dict = {int(k): list(v) for k, v in stops_dict.items()}

        for maj in range(cur_maj, tgt_maj + 1):
            stops = stops_dict.get(maj, [])
            for stop in stops:
                if maj == cur_maj and stop <= cur_min:
                    continue
                if maj == tgt_maj and stop > tgt_min:
                    continue
                patch = self.latest_patch_for_minor(available, maj, stop)
                if patch is not None:
                    path.append((maj, stop, patch))
        path.append(target)

        seen: set = set()
        unique: list[tuple] = []
        for v in path:
            if v not in seen and v > current:
                seen.add(v)
                unique.append(v)
        return unique

    # ── Pre/post hooks ──────────────────────────────────────────────────────
    def run_hook(self, hook: dict) -> bool:
        name = hook.get("name", "hook")
        timeout = int(hook.get("timeout", 300))
        kind = hook.get("type", "command")

        if kind == "command":
            cmd = hook["cmd"]
            rc, out, err = self.run(cmd, timeout=timeout)
            if rc != 0:
                self.fail(name, (err or out)[:300])
                return False
            self.step(name, "OK", out[:120] if out else "")
            return True

        if kind == "command_until":
            cmd = hook["cmd"]
            pattern = hook.get("expect_output_match", r"^\s*0\s*$")
            poll = int(hook.get("poll_interval", 30))
            start = time.time()
            self.log.info(f"⏳ {name} (max {timeout//60} min)...")
            while time.time() - start < timeout:
                rc, out, _ = self.run(cmd, timeout=60)
                if rc == 0 and re.search(pattern, out, re.M):
                    self.step(name, "OK",
                              f"Took {int(time.time()-start)}s")
                    return True
                time.sleep(poll)
            self.fail(name, f"Did not match in {timeout}s")
            return False

        if kind == "http":
            import urllib3
            urllib3.disable_warnings()
            url = hook["url"]
            expected = int(hook.get("expected_status", 200))
            verify = not bool(hook.get("insecure", False))
            try:
                r = requests.get(url, timeout=timeout, verify=verify)
                if r.status_code == expected:
                    self.step(name, "OK", f"{url} → HTTP {r.status_code}")
                    return True
                self.fail(name, f"HTTP {r.status_code} (expected {expected})")
                return False
            except Exception as e:
                self.fail(name, str(e))
                return False

        self.fail(name, f"Unknown hook type: {kind}")
        return False

    # ── Backup files ────────────────────────────────────────────────────────
    def cleanup_old_backups(self) -> None:
        for entry in self.cfg["backup_files"]:
            pattern = entry.get("glob")
            keep = int(entry.get("keep", 1))
            if not pattern:
                continue
            files = sorted(glob(pattern), key=os.path.getmtime)
            for old in files[:-keep] if keep else files:
                try:
                    os.remove(old)
                    self.log.info(f"Removed old backup: {old}")
                except OSError as e:
                    self.log.warning(f"Couldn't remove {old}: {e}")

    def copy_backup_sidecars(self) -> None:
        for entry in self.cfg["backup_files"]:
            copy = entry.get("copy")
            if not copy:
                continue
            src = copy["from"]
            dst = copy["to"].format(timestamp=self.timestamp)
            if os.path.exists(src):
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
                self.report.backup_files.append(dst)
                self.step(f"Copied {os.path.basename(src)}", "OK", dst)
            else:
                self.warn(f"Source not found: {src}")

    # ── Healthcheck wait ────────────────────────────────────────────────────
    def wait_for_healthy(self) -> bool:
        hc = self.cfg["healthcheck"]
        kind = hc["type"]
        timeout = int(hc["timeout"])
        poll = int(hc["poll_interval"])

        if kind == "docker":
            return self._wait_docker_healthy(timeout, poll)
        if kind == "http":
            return self._wait_http_ok(hc["url"],
                                       int(hc.get("expected_status", 200)),
                                       timeout, poll,
                                       not bool(hc.get("insecure")))
        if kind == "command":
            return self._wait_cmd_ok(hc["cmd"], timeout, poll,
                                      hc.get("expect_output_match"))

        self.fail("Healthcheck", f"Unknown type: {kind}")
        return False

    def _wait_docker_healthy(self, timeout: int, poll: int) -> bool:
        start = time.time()
        self.log.info(f"⏳ Waiting for container healthy (max {timeout//60} min)...")
        while time.time() - start < timeout:
            rc, out, _ = self.run(
                f"docker inspect --format='{{{{.State.Health.Status}}}}' "
                f"{self.svc['container_name']}",
                timeout=30,
            )
            status = out.strip().strip("'")
            if status == "healthy":
                self.step("Container healthy", "OK",
                          f"Took {int(time.time()-start)}s")
                return True
            if status == "unhealthy":
                self.fail("Container unhealthy", "Reported unhealthy")
                return False
            time.sleep(poll)
        self.fail("Health timeout", f"Not healthy after {timeout}s")
        return False

    def _wait_http_ok(self, url: str, expected: int, timeout: int,
                       poll: int, verify: bool) -> bool:
        import urllib3
        urllib3.disable_warnings()
        start = time.time()
        self.log.info(f"⏳ Polling {url} (max {timeout//60} min)...")
        while time.time() - start < timeout:
            try:
                r = requests.get(url, timeout=10, verify=verify)
                if r.status_code == expected:
                    self.step("HTTP healthy", "OK",
                              f"{url} → {r.status_code} in {int(time.time()-start)}s")
                    return True
            except Exception:
                pass
            time.sleep(poll)
        self.fail("HTTP wait timeout", f"{url} never returned {expected}")
        return False

    def _wait_cmd_ok(self, cmd: str, timeout: int, poll: int,
                      pattern: Optional[str]) -> bool:
        start = time.time()
        self.log.info(f"⏳ Polling command (max {timeout//60} min)...")
        while time.time() - start < timeout:
            rc, out, _ = self.run(cmd, timeout=30)
            if rc == 0 and (not pattern or re.search(pattern, out, re.M)):
                self.step("Command healthy", "OK",
                          f"Took {int(time.time()-start)}s")
                return True
            time.sleep(poll)
        self.fail("Command wait timeout", f"Never succeeded in {timeout}s")
        return False

    # ── Rollback ────────────────────────────────────────────────────────────
    def _rollback(self, reason: str) -> None:
        self.log.warning(f"🔄 Rolling back — reason: {reason}")
        state = self.load_state()
        bak = state.get("compose_bak")
        if self.restore_compose(bak):
            rc, _, err = self.run(
                f"docker compose pull {self.svc['name']} && "
                f"docker compose up -d {self.svc['name']}",
                timeout=900,
            )
            if rc == 0:
                self.step("Rollback", "OK", "Restored compose and restarted")
            else:
                self.fail("Rollback restart", err[:300])
        else:
            self.warn("Rollback", "No compose backup found to restore")
        self.clear_state()

    # ── Main upgrade loop ───────────────────────────────────────────────────
    def main(self) -> int:
        self.log.info("=" * 60)
        self.log.info(f"  compose-updater — service: {self.svc['name']}")
        self.log.info("=" * 60)

        if not self.acquire_lock():
            return 1

        free_disk_gb = 0.0
        try:
            ok, free_disk_gb = self.check_disk()
            if not ok:
                self.report.status = "aborted_disk"
                return 1

            # Current version
            content = self.read_compose()
            current = self.current_version(content)
            if not current:
                self.fail("Read current version",
                          f"Couldn't find {self.svc['image']}:<tag> in compose")
                self.report.status = "failed"
                return 1
            current_str = ".".join(str(x) for x in current)
            self.report.current_version = current_str
            self.step("Current version", "OK", current_str)

            # Available versions
            self.log.info("🔍 Querying registry for available tags...")
            available = self.available_versions(self.svc["image"],
                                                  self.policy["tag_pattern"])
            if not available:
                self.fail("Registry query", "No matching tags returned")
                self.report.status = "failed"
                return 1
            self.step("Registry query", "OK", f"{len(available)} versions")

            # Target version
            if self.force_version:
                target = self.parse_version(self.force_version,
                                              self.policy["tag_pattern"])
                if not target:
                    self.fail("Forced version invalid",
                              f"{self.force_version} doesn't match tag_pattern")
                    self.report.status = "failed"
                    return 1
            elif self.policy.get("same_major_only"):
                same = [v for v in available if v[0] == current[0]]
                target = max(same) if same else None
            else:
                target = max(available)

            if target is None or target <= current:
                self.step("Up to date", "OK", f"v{current_str} is the latest")
                self.report.status = "no_update"
                return 0

            target_str = ".".join(str(x) for x in target)
            self.report.target_version = target_str

            if target[0] > current[0]:
                if self.policy.get("block_majors"):
                    self.fail("Major bump blocked",
                              f"v{current_str} → v{target_str} requires manual approval")
                    self.report.status = "aborted_disk"  # repurpose-ish; not fatal
                    return 1
                self.warn("Major version upgrade",
                          f"Crossing major boundary v{current[0]} → v{target[0]}; "
                          "review release notes for breaking changes")

            self.log.info(f"🆕 Update available: {current_str} → {target_str}")

            # Upgrade path
            path = self.upgrade_path(current, target, available)
            path_strs = [".".join(str(x) for x in v) for v in path]
            self.report.upgrade_path = path_strs
            self.step("Upgrade path", "OK", " → ".join(path_strs))

            if self.dry_run:
                self.log.info("Dry-run: stopping before any mutating action")
                self.report.status = "no_update"
                return 0

            # Pre-update hooks (backup)
            if not self.skip_backup:
                self.log.info("📦 Running pre-update hooks...")
                self.cleanup_old_backups()
                for hook in self.cfg["pre_update"]:
                    if not self.run_hook(hook):
                        self.report.status = "failed"
                        self._rollback("pre_update_hook_failed")
                        return 1
                self.copy_backup_sidecars()

            # Step through each version in the upgrade path
            for v in path:
                v_str = ".".join(str(x) for x in v)
                self.log.info(f"\n{'─'*60}\n  Upgrading to {v_str}\n{'─'*60}")

                new_content = self.update_compose_image(
                    content, self.svc["image"], self.format_tag(v))

                # Companion images (e.g., a runner that pins to the same version)
                for comp in self.cfg["companion_images"]:
                    if comp.get("sync_version_with") == "service":
                        comp_tag = comp["tag_template"].format(*v)
                        new_content = self.update_compose_image(
                            new_content, comp["image"], comp_tag)
                        self.step(f"Companion {comp['image']}", "OK",
                                  f"→ {comp_tag}")

                compose_bak = self.write_compose(new_content)
                content = new_content
                self.save_state({"compose_bak": compose_bak,
                                 "upgrading_to": v_str})
                self.step(f"Compose updated to v{v_str}", "OK")

                # Pull + up
                services_arg = " ".join(
                    [self.svc["name"]] + [c["image"].split("/")[-1]
                                            for c in self.cfg["companion_images"]
                                            if c.get("sync_version_with") == "service"]
                )
                # Use service name from compose, not image, for companion: trust user config to align.
                services_for_compose = self.svc["name"]
                for comp in self.cfg["companion_images"]:
                    if comp.get("compose_service"):
                        services_for_compose += " " + comp["compose_service"]

                rc, _, err = self.run(
                    f"docker compose pull {services_for_compose}", timeout=600)
                if rc != 0:
                    self.fail("docker compose pull", err[:300])
                    self.report.status = "failed"
                    self._rollback("pull_failed")
                    return 1
                self.step("docker compose pull", "OK")

                rc, _, err = self.run(
                    f"docker compose up -d {services_for_compose}", timeout=1800)
                if rc != 0:
                    self.fail("docker compose up", err[:300])
                    self.report.status = "failed"
                    self._rollback("up_failed")
                    return 1
                self.step("docker compose up -d", "OK")

                # Healthcheck
                if not self.wait_for_healthy():
                    self.report.status = "failed"
                    self._rollback("unhealthy")
                    return 1

                # Post-update hooks
                for hook in self.cfg["post_update"]:
                    if not self.run_hook(hook):
                        self.report.status = "failed"
                        self._rollback("post_update_hook_failed")
                        return 1

                self.step(f"✅ Upgrade to v{v_str} complete", "OK")

            self.report.status = "success"
            self.step("🎉 All upgrades complete", "OK",
                      f"v{current_str} → v{target_str}")
            self.clear_state()

        except KeyboardInterrupt:
            self.report.status = "failed"
            self._rollback("interrupted")

        except Exception:
            self.report.status = "failed"
            self.fail("Unexpected error", traceback.format_exc()[:500])
            self._rollback("exception")
            return 1

        finally:
            self.report.finalize()
            self._notify(free_disk_gb)
            self._rotate_logs()
            self.release_lock()

        return 0 if self.report.status in ("success", "no_update") else 1

    # ── Notifications ───────────────────────────────────────────────────────
    def _notify(self, free_disk_gb: float) -> None:
        for notif in self.cfg["notifications"]:
            if not notif.get("enabled", False):
                continue
            on_status = notif.get("on_status", ["success", "failure", "no_update"])
            mapped_status = self.report.status if self.report.status != "running" else "failure"
            if mapped_status not in on_status:
                continue
            try:
                if notif["type"] == "email":
                    self._send_email(notif, free_disk_gb)
                elif notif["type"] == "webhook":
                    self._send_webhook(notif)
                else:
                    self.warn("Unknown notification", notif["type"])
            except Exception as e:
                self.log.error(f"Notification {notif['type']} failed: {e}")

    def _send_email(self, notif: dict, free_disk_gb: float) -> None:
        subject = self._render_subject(notif)
        html = self._render_html(free_disk_gb)
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = notif["from"]
        msg["To"] = notif["to"]
        msg.attach(MIMEText(html, "html"))
        with smtplib.SMTP(notif["smtp_host"], int(notif.get("smtp_port", 587))) as s:
            s.ehlo()
            s.starttls()
            s.login(notif["smtp_user"], notif["smtp_password"])
            s.sendmail(notif["from"], [notif["to"]], msg.as_string())
        self.step("Email sent", "OK", notif["to"])

    def _send_webhook(self, notif: dict) -> None:
        payload = {
            "service": self.svc["name"],
            "status": self.report.status,
            "from": self.report.current_version,
            "to": self.report.target_version,
            "duration_s": self.report.duration_seconds,
            "errors": self.report.errors,
            "started_at": self.report.started_at,
            "finished_at": self.report.finished_at,
        }
        method = notif.get("method", "POST").upper()
        r = requests.request(method, notif["url"], json=payload, timeout=10)
        r.raise_for_status()
        self.step("Webhook delivered", "OK", notif["url"])

    def _render_subject(self, notif: dict) -> str:
        tpl = notif.get("subject_template",
                       "{status_icon} {service_name} upgrade: {summary}")
        icons = {"success": "🚀", "no_update": "✅", "failed": "🚨", "aborted_disk": "⚠️"}
        summaries = {
            "success": f"v{self.report.current_version} → v{self.report.target_version}",
            "no_update": f"already on v{self.report.current_version}",
            "failed": "rollback executed",
            "aborted_disk": "low disk",
        }
        return tpl.format(
            status_icon=icons.get(self.report.status, "🤖"),
            service_name=self.svc["name"],
            summary=summaries.get(self.report.status, self.report.status),
        )

    def _render_html(self, free_disk_gb: float) -> str:
        """Minimal but tidy HTML report."""
        r = self.report
        dur_str = f"{r.duration_seconds//60}m {r.duration_seconds%60}s"
        banner_map = {
            "success":      ("#1a7f37", "🚀", f"{r.service_name}: upgraded to v{r.target_version}"),
            "no_update":    ("#0969da", "✅", f"{r.service_name}: up to date (v{r.current_version})"),
            "aborted_disk": ("#9a6700", "⚠️", "Aborted — insufficient disk"),
            "failed":       ("#cf222e", "🚨", "Upgrade FAILED — rollback executed"),
        }
        color, icon, banner_text = banner_map.get(
            r.status, ("#666", "🤖", r.status.upper()))

        steps_html = "".join(
            f"<tr><td style='padding:6px 12px;font-size:13px'>"
            f"{'✅' if s['status']=='OK' else ('❌' if s['status']=='FAIL' else '⚠️')} "
            f"{s['step']}{' — '+s['detail'][:120] if s.get('detail') else ''}"
            f"</td><td style='padding:6px 12px;font-size:11px;color:#888;"
            f"text-align:right'>{s['time'][11:19]}</td></tr>"
            for s in r.steps
        )
        backup_block = ""
        if r.backup_files:
            files = "".join(f"<li style='font-family:monospace;font-size:12px'>{f}</li>"
                            for f in r.backup_files)
            backup_block = (
                f"<div style='background:#f0fff4;border:1px solid #bbf7d0;"
                f"border-radius:8px;padding:14px;margin:14px 0'>"
                f"<b>📦 Backup files</b><ul>{files}</ul></div>"
            )
        errors_block = ""
        if r.errors:
            items = "".join(
                f"<li><b>{e['step']}</b>: {e['detail'][:200]}</li>" for e in r.errors)
            errors_block = (
                f"<div style='background:#fff5f5;border:1px solid #fecaca;"
                f"border-radius:8px;padding:14px;margin:14px 0;color:#991b1b'>"
                f"<b>❌ Errors</b><ul>{items}</ul></div>"
            )
        path_block = ""
        if r.upgrade_path:
            arrows = " → ".join(f"v{v}" for v in r.upgrade_path)
            path_block = (
                f"<div style='background:#eff6ff;border:1px solid #bfdbfe;"
                f"border-radius:8px;padding:14px;margin:14px 0;color:#1e40af'>"
                f"<b>🛤️  Upgrade path:</b> v{r.current_version} → {arrows}</div>"
            )

        return f"""<!DOCTYPE html><html><body style='margin:0;padding:0;
background:#f1f5f9;font-family:-apple-system,Segoe UI,Helvetica,sans-serif'>
<table width='100%' cellpadding='0' cellspacing='0' style='padding:24px 12px'>
<tr><td align='center'>
<table width='620' cellpadding='0' cellspacing='0' style='background:#fff;
border-radius:14px;overflow:hidden;box-shadow:0 4px 20px rgba(0,0,0,.08)'>
<tr><td style='background:{color};padding:24px;text-align:center'>
  <div style='font-size:36px'>{icon}</div>
  <div style='color:#fff;font-size:20px;font-weight:700;margin-top:8px'>{banner_text}</div>
  <div style='color:rgba(255,255,255,.7);font-size:12px;margin-top:6px'>
    duration {dur_str} · {free_disk_gb:.1f}GB free</div>
</td></tr>
<tr><td style='padding:24px'>
  {path_block}
  {backup_block}
  {errors_block}
  <div style='font-weight:700;margin:18px 0 6px;color:#1e293b'>📋 Steps</div>
  <table width='100%' style='border:1px solid #e2e8f0;border-radius:8px'>
    {steps_html}
  </table>
  <p style='color:#94a3b8;font-size:11px;margin-top:18px;text-align:center'>
    Generated by compose-updater · log: {self.log_file}
  </p>
</td></tr></table></td></tr></table></body></html>"""

    # ── Log rotation ────────────────────────────────────────────────────────
    def _rotate_logs(self) -> None:
        files = sorted(Path(self.cfg["log_dir"]).glob("update_*.log"),
                       key=os.path.getmtime)
        for old in files[:-int(self.cfg["max_log_files"])]:
            try:
                os.remove(old)
            except OSError:
                pass


# ─────────────────────────────────────────────────────────────────────────────
#  CLI
# ─────────────────────────────────────────────────────────────────────────────

def main() -> int:
    p = argparse.ArgumentParser(
        description="Safe, config-driven docker-compose service updater.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples:\n"
               "  compose_updater.py examples/gitlab-ce.yaml\n"
               "  compose_updater.py myservice.yaml --dry-run\n"
               "  compose_updater.py myservice.yaml --force-version 18.11.3\n",
    )
    p.add_argument("config", help="Path to YAML config file")
    p.add_argument("--dry-run", action="store_true",
                   help="Plan but don't actually pull/up/restart")
    p.add_argument("--force-version", metavar="X.Y.Z",
                   help="Target a specific version instead of latest")
    p.add_argument("--skip-backup", action="store_true",
                   help="Skip pre_update hooks (backup, etc.)")
    p.add_argument("--check-only", action="store_true",
                   help="Print the would-be target version and exit")
    args = p.parse_args()

    try:
        cfg = load_config(args.config)
    except Exception as e:
        sys.exit(f"ERROR: failed to load config: {e}")

    if args.check_only:
        # Lightweight: don't acquire lock, don't log to file
        u = Updater(cfg, dry_run=True, force_version=args.force_version)
        content = u.read_compose()
        current = u.current_version(content)
        if not current:
            print(f"could not parse current version from {u.svc['compose_file']}")
            return 1
        available = u.available_versions(u.svc["image"], u.policy["tag_pattern"])
        if not available:
            print("no candidate versions found in registry")
            return 1
        target = max(available)
        print(f"service:  {u.svc['name']}")
        print(f"current:  {'.'.join(str(x) for x in current)}")
        print(f"latest:   {'.'.join(str(x) for x in target)}")
        print(f"action:   {'upgrade' if target > current else 'up to date'}")
        return 0

    u = Updater(cfg,
                dry_run=args.dry_run,
                force_version=args.force_version,
                skip_backup=args.skip_backup)
    return u.main()


if __name__ == "__main__":
    sys.exit(main())
