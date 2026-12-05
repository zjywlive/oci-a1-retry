#!/usr/bin/env python3
"""Keep retrying an OCI Always Free Ampere A1 launch until capacity frees up.

Works in any region: the target region is the profile's home region, which is
the only region where Always Free resources can be created.
"""

import argparse
import base64
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import random
import re
import sys
import tempfile
import time
import uuid

import oci


SHAPE = "VM.Standard.A1.Flex"
# Always Free A1 allowance per tenancy (Oracle halved it from 4/24 in 2026).
FREE_A1_OCPUS = 2
FREE_A1_MEMORY_GB = 12
FREE_STORAGE_GB = 200
MIN_BOOT_GB = 50
OPERATING_SYSTEMS = {
    # --os value: (OCI operating_system, default version, SSH user)
    "ubuntu": ("Canonical Ubuntu", "24.04", "ubuntu"),
    "oracle-linux": ("Oracle Linux", "9", "opc"),
}
MONITOR = "Compute Instance Monitoring"
PLUGINS_OFF = (
    "Vulnerability Scanning",
    "OS Management Hub Agent",
    "Management Agent",
    "Custom Logs Monitoring",
    "Compute RDMA GPU Monitoring",
    "Compute Instance Run Command",
    "Compute HPC RDMA Auto-Configuration",
    "Compute HPC RDMA Authentication",
    "Cloud Guard Workload Protection",
    "Block Volume Management",
    "Bastion",
)
NO_RETRY = oci.retry.NoneRetryStrategy()
AMBIGUOUS_ERRORS = (oci.exceptions.ConnectTimeout, oci.exceptions.RequestException)
# OCI tokens expire after 24 hours. Allow for clock drift on long-running jobs.
TOKEN_MAX_AGE = 23 * 60 * 60
NETWORK_CIDR = "10.0.0.0/16"
SUBNET_CIDR = "10.0.0.0/24"

# Oracle may reclaim an Always Free instance whose CPU (p95), network and
# memory all stay under 20% for 7 days. This unit keeps CPU near 30% while the
# machine is idle and yields to everything else (its own slice has weight 1).
KEEPALIVE_CLOUD_INIT = """#cloud-config
write_files:
  - path: /etc/systemd/system/keepalive.slice
    content: |
      [Unit]
      Description=Lowest-priority slice for the OCI idle-reclaim keep-alive
      [Slice]
      CPUWeight=1
  - path: /etc/systemd/system/keepalive-cpu.service
    content: |
      [Unit]
      Description=Keep CPU above the OCI Always Free idle threshold; yields to real work
      After=network.target
      [Service]
      Slice=keepalive.slice
      ExecStart=/bin/sh -c "while :; do :; done"
      Nice=19
      CPUSchedulingPolicy=idle
      CPUQuota={quota}%
      Restart=always
      RestartSec=10
      [Install]
      WantedBy=multi-user.target
runcmd:
  - [systemctl, daemon-reload]
  - [systemctl, enable, --now, keepalive-cpu.service]
"""


class ConfigurationError(Exception):
    """The request needs human review before any more attempts."""


def log(message):
    print(f"[{datetime.now().astimezone():%Y-%m-%d %H:%M:%S %Z}] {message}", flush=True)


def all_items(call, **kwargs):
    return oci.pagination.list_call_get_all_results(call, **kwargs).data


def exactly_one(items, label):
    if len(items) != 1:
        raise ConfigurationError(f"Expected exactly one {label}; found {len(items)}.")
    return items[0]


def read_public_key(path):
    key = Path(path).expanduser().read_text(encoding="utf-8").strip()
    if not re.fullmatch(
        r"(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/]+={0,2}(?: [^\r\n]+)?",
        key,
    ):
        raise ConfigurationError("Use a single OpenSSH public key (.pub), never a private key.")
    # Comments identify the operator locally and are unnecessary in the API payload.
    return " ".join(key.split()[:2])


def keepalive_user_data(ocpus):
    # About 30% of the whole instance: 0.3 * OCPUs, expressed as % of one CPU.
    quota = max(1, round(30 * ocpus))
    text = KEEPALIVE_CLOUD_INIT.replace("{quota}", str(quota))
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


@dataclass(frozen=True)
class Settings:
    name: str = "free-a1"
    ocpus: float = FREE_A1_OCPUS
    memory_gb: float = FREE_A1_MEMORY_GB
    boot_gb: int = 100
    os: str = "ubuntu"
    os_version: str = ""
    minimal: bool = False
    image_id: str = ""
    subnet_id: str = ""
    ads: tuple = ()
    keepalive: bool = False
    allow_paid: bool = False

    @property
    def ssh_user(self):
        return OPERATING_SYSTEMS[self.os][2]

    def validate(self):
        if not 1 <= self.ocpus <= 80 or self.ocpus != int(self.ocpus):
            raise ConfigurationError("--ocpus must be a whole number from 1 to 80.")
        if not self.ocpus <= self.memory_gb <= 64 * self.ocpus:
            raise ConfigurationError("--memory must be between 1 and 64 GB per OCPU.")
        if self.boot_gb < MIN_BOOT_GB:
            raise ConfigurationError(f"--boot-gb must be at least {MIN_BOOT_GB}.")
        if self.minimal and self.os != "ubuntu":
            raise ConfigurationError("--minimal only applies to Ubuntu.")
        if not self.allow_paid:
            if self.ocpus > FREE_A1_OCPUS or self.memory_gb > FREE_A1_MEMORY_GB:
                raise ConfigurationError(
                    f"{self.ocpus:g} OCPU / {self.memory_gb:g} GB exceeds the Always Free A1 "
                    f"allowance ({FREE_A1_OCPUS} OCPU / {FREE_A1_MEMORY_GB} GB). "
                    "Pass --allow-paid only if you accept charges."
                )
            if self.boot_gb > FREE_STORAGE_GB:
                raise ConfigurationError(f"--boot-gb above {FREE_STORAGE_GB} is never free.")


@dataclass(frozen=True)
class Target:
    region: str
    compartment: str
    domains: tuple
    subnet: str
    subnet_name: str
    image: str
    image_name: str
    public_key: str


def ad_number(domain_name):
    match = re.search(r"AD-(\d+)$", domain_name.upper())
    return int(match.group(1)) if match else None


class Oracle:
    def __init__(self, config):
        self.region = config["region"]
        self.tenancy = config["tenancy"]
        self.identity = oci.identity.IdentityClient(config)
        self.compute = oci.core.ComputeClient(config, timeout=(10, 30))
        self.network = oci.core.VirtualNetworkClient(config)
        self.storage = oci.core.BlockstorageClient(config)

    def check_home_region(self):
        subscriptions = all_items(self.identity.list_region_subscriptions, tenancy_id=self.tenancy)
        home = next((s.region_name for s in subscriptions if s.is_home_region), None)
        if home != self.region:
            raise ConfigurationError(
                f"The profile uses {self.region}, but Always Free resources can only be created "
                f"in the home region ({home}). Set region={home} in your OCI config."
            )

    def availability_domains(self, wanted):
        domains = sorted(
            all_items(self.identity.list_availability_domains, compartment_id=self.tenancy),
            key=lambda d: d.name,
        )
        if not domains:
            raise ConfigurationError("No availability domains are visible to this profile.")
        if not wanted:
            return tuple(d.name for d in domains)
        chosen = tuple(d.name for d in domains if ad_number(d.name) in wanted)
        missing = set(wanted) - {ad_number(name) for name in chosen}
        if missing:
            available = ", ".join(str(ad_number(d.name)) for d in domains)
            raise ConfigurationError(f"AD {sorted(missing)} not found; this region has AD {available}.")
        return chosen

    def public_subnets(self):
        found = []
        for vcn in all_items(self.network.list_vcns, compartment_id=self.tenancy):
            if vcn.lifecycle_state != "AVAILABLE":
                continue
            for subnet in all_items(
                self.network.list_subnets, compartment_id=self.tenancy, vcn_id=vcn.id
            ):
                if (subnet.lifecycle_state == "AVAILABLE"
                        and subnet.prohibit_public_ip_on_vnic is False
                        and not subnet.availability_domain):
                    found.append(subnet)
        return found

    def subnet(self, subnet_id):
        if subnet_id:
            subnet = self.network.get_subnet(subnet_id).data
            if subnet.lifecycle_state != "AVAILABLE" or subnet.prohibit_public_ip_on_vnic is not False:
                raise ConfigurationError("--subnet-id must be an available subnet that allows public IPs.")
            if subnet.availability_domain:
                raise ConfigurationError("--subnet-id must be a regional subnet, not an AD-specific one.")
            return subnet
        subnets = self.public_subnets()
        if not subnets:
            raise ConfigurationError(
                "No public subnet found in the root compartment. Run the `network` command once "
                "to create one, or pass --subnet-id."
            )
        if len(subnets) > 1:
            names = "; ".join(f"{s.display_name} ({s.id})" for s in subnets)
            raise ConfigurationError(f"Several public subnets found, pass --subnet-id with one of: {names}")
        return subnets[0]

    def image(self, settings):
        if settings.image_id:
            image = self.compute.get_image(settings.image_id).data
            if image.lifecycle_state != "AVAILABLE":
                raise ConfigurationError(f"Image {image.display_name} is {image.lifecycle_state}.")
            return image
        operating_system, default_version, _ = OPERATING_SYSTEMS[settings.os]
        version = settings.os_version or default_version
        images = all_items(
            self.compute.list_images, compartment_id=self.tenancy, operating_system=operating_system,
            shape=SHAPE, lifecycle_state="AVAILABLE", sort_by="TIMECREATED", sort_order="DESC",
        )
        if settings.minimal:
            matches = [i for i in images if i.operating_system_version.startswith(f"{version} Minimal")]
        else:
            matches = [i for i in images if i.operating_system_version == version]
        if not matches:
            versions = sorted({i.operating_system_version for i in images})
            raise ConfigurationError(
                f"No {operating_system} {version}{' Minimal' if settings.minimal else ''} image "
                f"for {SHAPE}. Available versions: {', '.join(versions)}."
            )
        return matches[0]

    def resolve(self, settings, public_key):
        self.check_home_region()
        domains = self.availability_domains(settings.ads)
        subnet = self.subnet(settings.subnet_id)
        image = self.image(settings)
        return Target(
            self.region, self.tenancy, domains, subnet.id, subnet.display_name,
            image.id, image.display_name, public_key,
        )

    def preflight(self, target, settings):
        children = all_items(
            self.identity.list_compartments,
            compartment_id=self.tenancy,
            compartment_id_in_subtree=True,
            access_level="ANY",
            lifecycle_state="ACTIVE",
        )
        used_gb = 0
        a1_ocpus = 0
        a1_memory = 0
        for parent in (self.tenancy, *(compartment.id for compartment in children)):
            for instance in all_items(self.compute.list_instances, compartment_id=parent):
                if instance.lifecycle_state == "TERMINATED":
                    continue
                if instance.display_name == settings.name:
                    raise ConfigurationError(
                        f"An instance named {settings.name} already exists ({instance.lifecycle_state}). "
                        "Pick another --name or inspect OCI Instances."
                    )
                if instance.shape == SHAPE:
                    config = instance.shape_config
                    a1_ocpus += getattr(config, "ocpus", None) or 0
                    a1_memory += getattr(config, "memory_in_gbs", None) or 0
            volumes = all_items(self.storage.list_volumes, compartment_id=parent)
            for domain in target.domains:
                volumes += all_items(
                    self.storage.list_boot_volumes, availability_domain=domain, compartment_id=parent
                )
            for volume in volumes:
                if volume.lifecycle_state == "TERMINATED":
                    continue
                if not isinstance(volume.size_in_gbs, int) or volume.size_in_gbs <= 0:
                    raise ConfigurationError("A volume size could not be verified.")
                used_gb += volume.size_in_gbs
        if not settings.allow_paid:
            if (a1_ocpus + settings.ocpus > FREE_A1_OCPUS
                    or a1_memory + settings.memory_gb > FREE_A1_MEMORY_GB):
                raise ConfigurationError(
                    f"Existing A1 instances already use {a1_ocpus:g} OCPU / {a1_memory:g} GB; adding "
                    f"{settings.ocpus:g} / {settings.memory_gb:g} would exceed the free "
                    f"{FREE_A1_OCPUS} OCPU / {FREE_A1_MEMORY_GB} GB."
                )
            if used_gb + settings.boot_gb > FREE_STORAGE_GB:
                raise ConfigurationError(
                    f"{used_gb} GB of volumes already exist; adding {settings.boot_gb} GB would "
                    f"exceed the free {FREE_STORAGE_GB} GB."
                )
        return used_gb

    def public_ipv4(self, target, instance):
        attachments = all_items(
            self.compute.list_vnic_attachments,
            compartment_id=target.compartment,
            instance_id=instance,
        )
        for attachment in attachments:
            if attachment.lifecycle_state == "ATTACHED":
                vnic = self.network.get_vnic(attachment.vnic_id).data
                if vnic.is_primary and vnic.public_ip:
                    return vnic.public_ip
        return None

    def create_network(self, prefix):
        """Create a VCN, internet gateway, default route and one public subnet."""
        existing = self.public_subnets()
        if existing:
            names = ", ".join(s.display_name for s in existing)
            raise ConfigurationError(f"A public subnet already exists ({names}); nothing to create.")
        m = oci.core.models
        waiter = {"succeed_on_not_found": False, "max_wait_seconds": 300}
        vcn = self.network.create_vcn(m.CreateVcnDetails(
            compartment_id=self.tenancy, cidr_blocks=[NETWORK_CIDR],
            display_name=f"{prefix}-vcn", dns_label="freevcn",
        )).data
        vcn = oci.wait_until(self.network, self.network.get_vcn(vcn.id), "lifecycle_state",
                             "AVAILABLE", **waiter).data
        log(f"Created VCN {vcn.display_name}.")
        gateway = self.network.create_internet_gateway(m.CreateInternetGatewayDetails(
            compartment_id=self.tenancy, vcn_id=vcn.id, is_enabled=True,
            display_name=f"{prefix}-igw",
        )).data
        oci.wait_until(self.network, self.network.get_internet_gateway(gateway.id),
                       "lifecycle_state", "AVAILABLE", **waiter)
        table = self.network.get_route_table(vcn.default_route_table_id).data
        rules = [r for r in table.route_rules if r.destination != "0.0.0.0/0"]
        rules.append(m.RouteRule(destination="0.0.0.0/0", destination_type="CIDR_BLOCK",
                                 network_entity_id=gateway.id))
        self.network.update_route_table(table.id, m.UpdateRouteTableDetails(route_rules=rules))
        log("Created internet gateway and default route.")
        subnet = self.network.create_subnet(m.CreateSubnetDetails(
            compartment_id=self.tenancy, vcn_id=vcn.id, cidr_block=SUBNET_CIDR,
            display_name=f"{prefix}-public-subnet", dns_label="public",
            prohibit_public_ip_on_vnic=False, route_table_id=vcn.default_route_table_id,
            security_list_ids=[vcn.default_security_list_id],
        )).data
        subnet = oci.wait_until(self.network, self.network.get_subnet(subnet.id), "lifecycle_state",
                                "AVAILABLE", **waiter).data
        log(f"Created public subnet {subnet.display_name}. The default security list allows SSH (22).")
        return subnet


def launch_details(target, settings, domain):
    m = oci.core.models
    plugins = [m.InstanceAgentPluginConfigDetails(name=MONITOR, desired_state="ENABLED")]
    plugins.extend(
        m.InstanceAgentPluginConfigDetails(name=name, desired_state="DISABLED")
        for name in PLUGINS_OFF
    )
    metadata = {"ssh_authorized_keys": target.public_key}
    if settings.keepalive:
        metadata["user_data"] = keepalive_user_data(settings.ocpus)
    return m.LaunchInstanceDetails(
        compartment_id=target.compartment,
        availability_domain=domain,
        display_name=settings.name,
        shape=SHAPE,
        shape_config=m.LaunchInstanceShapeConfigDetails(
            ocpus=settings.ocpus, memory_in_gbs=settings.memory_gb
        ),
        create_vnic_details=m.CreateVnicDetails(
            subnet_id=target.subnet,
            assign_public_ip=True,
            assign_ipv6_ip=False,
            assign_private_dns_record=True,
        ),
        source_details=m.InstanceSourceViaImageDetails(
            source_type="image",
            image_id=target.image,
            boot_volume_size_in_gbs=settings.boot_gb,
            boot_volume_vpus_per_gb=10,
        ),
        metadata=metadata,
        is_pv_encryption_in_transit_enabled=True,
        instance_options=m.InstanceOptions(are_legacy_imds_endpoints_disabled=True),
        availability_config=m.LaunchInstanceAvailabilityConfigDetails(
            recovery_action="RESTORE_INSTANCE"
        ),
        agent_config=m.LaunchInstanceAgentConfigDetails(
            are_all_plugins_disabled=False,
            is_monitoring_disabled=False,
            plugins_config=plugins,
        ),
    )


def request_signature(details):
    # The AD rotates between attempts, so it is not part of the request identity.
    payload = oci.util.to_dict(details)
    payload.pop("availability_domain", None)
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


@contextmanager
def exclusive_state(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ConfigurationError("A retry process is already using this state file.") from exc
        yield


def read_state(path, signature):
    if not path.exists():
        return {"signature": signature}
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise ConfigurationError(f"{path} is not a state file.")
    if state.get("signature") == signature:
        return state
    if not state.get("token") and not state.get("instance_id"):
        # Nothing is in flight, so a changed request (for example a newer image) is safe.
        return {"signature": signature}
    raise ConfigurationError(
        "The local state holds an unresolved launch for a different request. "
        "Inspect it and OCI Instances before removing it."
    )


def save_state(path, state):
    tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temp_path = Path(tmp.name)
    try:
        with tmp:
            json.dump(state, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def capacity_error(exc):
    text = str(exc.message).lower()
    return exc.code in {"OutOfHostCapacity", "OUT_OF_HOST_CAPACITY"} or (
        exc.status in {400, 409, 500, 503}
        and ("out of host capacity" in text or "out of capacity for shape" in text)
    )


def wait_until_ready(oracle, target, instance_id, ssh_user):
    # Submission already succeeded. Any later errors must leave this ID intact.
    deadline = time.monotonic() + 20 * 60
    while time.monotonic() < deadline:
        instance = oracle.compute.get_instance(instance_id).data
        if instance.lifecycle_state == "RUNNING":
            ip = oracle.public_ipv4(target, instance_id)
            if ip:
                log(f"RUNNING. Public IPv4: {ip}. Log in with: ssh {ssh_user}@{ip}")
                return
        elif instance.lifecycle_state not in {"PROVISIONING", "STARTING", "CREATING_IMAGE"}:
            raise ConfigurationError(f"Instance is {instance.lifecycle_state}; check the OCI console.")
        time.sleep(10)
    raise ConfigurationError("Instance accepted, but RUNNING with a public IP was not verified yet.")


def run(oracle, target, settings, path, interval):
    signature = request_signature(launch_details(target, settings, target.domains[0]))
    with exclusive_state(path):
        state = read_state(path, signature)
        if state.get("instance_id"):
            log("A previous launch was accepted; checking its status.")
            wait_until_ready(oracle, target, state["instance_id"], settings.ssh_user)
            return

        backoff = interval
        attempt = 0
        rotation = 0
        while True:
            used = oracle.preflight(target, settings)
            if state.get("token") and state.get("domain") not in target.domains:
                # Retrying an unresolved token in another AD could create a second instance.
                raise ConfigurationError(
                    f"An unresolved launch is pending in {state.get('domain')}, which is not in the "
                    "selected ADs. Rerun with that AD or inspect OCI Instances first."
                )
            if not state.get("token"):
                domain = target.domains[rotation % len(target.domains)]
                rotation += 1
                state.update(token=uuid.uuid4().hex, token_time=time.time(), domain=domain)
                save_state(path, state)
            if time.time() - state["token_time"] >= TOKEN_MAX_AGE:
                raise ConfigurationError(
                    "A previous request remains unresolved and its retry token is expiring. "
                    "Inspect OCI Instances before removing the local state file."
                )

            attempt += 1
            domain = state["domain"]
            log(f"Attempt {attempt}: {target.region} AD-{ad_number(domain)}, {settings.ocpus:g} OCPU, "
                f"{settings.memory_gb:g} GB RAM, {settings.boot_gb} GB boot ({used} GB already allocated).")
            try:
                result = oracle.compute.launch_instance(
                    launch_details(target, settings, domain),
                    opc_retry_token=state["token"], retry_strategy=NO_RETRY,
                ).data
            except oci.exceptions.ServiceError as exc:
                if capacity_error(exc):
                    for key in ("token", "token_time", "domain"):
                        state.pop(key, None)
                    save_state(path, state)
                    delay = interval
                    backoff = interval
                    log("A1 capacity unavailable; waiting for the next attempt.")
                elif exc.status in {408, 429, 500, 502, 503, 504}:
                    delay = backoff
                    backoff = min(backoff * 2, max(interval, 1800))
                    log(f"OCI returned HTTP {exc.status}; retaining the retry token.")
                else:
                    raise
            except AMBIGUOUS_ERRORS:
                delay = backoff
                backoff = min(backoff * 2, max(interval, 1800))
                log("Network request did not complete; retaining the retry token.")
            else:
                if not result.id:
                    raise ConfigurationError("OCI accepted a request without returning an instance ID.")
                state["instance_id"] = result.id
                save_state(path, state)
                log("Launch accepted. Waiting for the instance and public IPv4.")
                wait_until_ready(oracle, target, result.id, settings.ssh_user)
                return
            time.sleep(delay + random.uniform(0, min(delay * 0.1, 30)))


def positive_seconds(value):
    seconds = int(value)
    if seconds < 30:
        raise argparse.ArgumentTypeError("use at least 30 seconds to avoid rate limiting")
    return seconds


def ad_list(value):
    try:
        numbers = tuple(sorted({int(part) for part in value.split(",") if part.strip()}))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("use AD numbers such as 1 or 1,2,3") from exc
    if not numbers or min(numbers) < 1:
        raise argparse.ArgumentTypeError("use AD numbers such as 1 or 1,2,3")
    return numbers


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("mode", choices=("plan", "run", "network"),
                        help="plan: read-only check; run: retry the launch; "
                             "network: create a VCN with one public subnet")
    parser.add_argument("--ssh-public-key", help="path to your OpenSSH .pub file (plan/run)")
    parser.add_argument("--oci-config", default="~/.oci/config")
    parser.add_argument("--profile", default="DEFAULT")
    parser.add_argument("--name", default="free-a1", help="instance display name (default free-a1)")
    parser.add_argument("--ocpus", type=float, default=FREE_A1_OCPUS)
    parser.add_argument("--memory", type=float, default=FREE_A1_MEMORY_GB, help="memory in GB")
    parser.add_argument("--boot-gb", type=int, default=100, help="boot volume size (default 100)")
    parser.add_argument("--os", choices=sorted(OPERATING_SYSTEMS), default="ubuntu")
    parser.add_argument("--os-version", default="",
                        help="e.g. 24.04 or 22.04 for Ubuntu, 9 or 8 for Oracle Linux")
    parser.add_argument("--minimal", action="store_true", help="use the Ubuntu Minimal image")
    parser.add_argument("--image-id", help="exact image OCID instead of the newest matching image")
    parser.add_argument("--subnet-id", help="public subnet OCID (default: the only public subnet)")
    parser.add_argument("--ad", type=ad_list, default=(),
                        help="AD numbers to try, e.g. 1 or 1,3 (default: all, in rotation)")
    parser.add_argument("--keepalive", action="store_true",
                        help="install a low-priority CPU load so Oracle never sees the VM as idle")
    parser.add_argument("--allow-paid", action="store_true",
                        help="skip the Always Free allowance checks (you may be charged)")
    parser.add_argument("--interval", type=positive_seconds, default=120,
                        help="seconds between attempts (default 120, minimum 30)")
    parser.add_argument("--state-file", help="default: ~/.local/state/oci-a1-retry/<region>-<name>.json")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    settings = Settings(
        name=args.name, ocpus=args.ocpus, memory_gb=args.memory, boot_gb=args.boot_gb,
        os=args.os, os_version=args.os_version, minimal=args.minimal,
        image_id=args.image_id or "", subnet_id=args.subnet_id or "", ads=args.ad,
        keepalive=args.keepalive, allow_paid=args.allow_paid,
    )
    try:
        config = oci.config.from_file(file_location=args.oci_config, profile_name=args.profile)
        oracle = Oracle(config)
        if args.mode == "network":
            oracle.check_home_region()
            oracle.create_network(args.name)
            return 0
        if not args.ssh_public_key:
            raise ConfigurationError("--ssh-public-key is required for plan and run.")
        settings.validate()
        key = read_public_key(args.ssh_public_key)
        target = oracle.resolve(settings, key)
        ads = ", ".join(f"AD-{ad_number(d)}" for d in target.domains)
        log(f"{settings.name} · {target.region} ({ads}) · {SHAPE} · {settings.ocpus:g} OCPU / "
            f"{settings.memory_gb:g} GB RAM · {target.image_name}")
        log(f"{settings.boot_gb} GB boot, subnet {target.subnet_name}, public IPv4, "
            f"keep-alive {'on' if settings.keepalive else 'off'}, SSH user {settings.ssh_user}.")
        if settings.allow_paid:
            log("--allow-paid: allowance checks are off; anything beyond Always Free is billed.")
        if args.mode == "plan":
            used = oracle.preflight(target, settings)
            log(f"Read-only plan passed. Volumes after creation: {used + settings.boot_gb}/"
                f"{FREE_STORAGE_GB} GB free allowance.")
        else:
            state_file = args.state_file or (
                f"~/.local/state/oci-a1-retry/{target.region}-{settings.name}.json"
            )
            run(oracle, target, settings, Path(state_file).expanduser(), args.interval)
    except KeyboardInterrupt:
        log("Stopped locally. Any accepted launch may still finish in OCI.")
        return 130
    except oci.exceptions.ServiceError as exc:
        log(f"Stopped: OCI HTTP {exc.status} ({exc.code}). Request ID: {exc.request_id or 'unknown'}.")
        return 1
    except (ConfigurationError, OSError, ValueError, KeyError, oci.exceptions.ClientError) as exc:
        log(f"Stopped: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
