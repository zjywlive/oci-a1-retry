#!/usr/bin/env python3
"""Retry one specific Always Free launch through the OCI Compute API."""

import argparse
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


REGION = "ap-tokyo-1"
DOMAIN_SUFFIX = "AP-TOKYO-1-AD-1"
NAME = "tokyo-free-vm"
VCN = "tokyo-public-vcn"
SUBNET = "public subnet-tokyo-public-vcn"
SHAPE = "VM.Standard.A1.Flex"
OCPUS = 2
MEMORY_GB = 12
BOOT_GB = 120
FREE_STORAGE_GB = 200
IMAGE = "Canonical-Ubuntu-24.04-Minimal-aarch64-2026.11.05-0"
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


@dataclass(frozen=True)
class Target:
    compartment: str
    domain: str
    subnet: str
    image: str
    public_key: str


class Oracle:
    def __init__(self, config):
        if config.get("region") != REGION:
            raise ConfigurationError(f"The selected OCI profile must use {REGION}.")
        self.tenancy = config["tenancy"]
        self.identity = oci.identity.IdentityClient(config)
        self.compute = oci.core.ComputeClient(config, timeout=(10, 30))
        self.network = oci.core.VirtualNetworkClient(config)
        self.storage = oci.core.BlockstorageClient(config)

    def resolve(self, public_key, image_id):
        subscriptions = all_items(
            self.identity.list_region_subscriptions, tenancy_id=self.tenancy
        )
        if not any(s.is_home_region and s.region_name == REGION for s in subscriptions):
            raise ConfigurationError(f"Always Free target {REGION} is not the profile's home region.")

        domains = all_items(self.identity.list_availability_domains, compartment_id=self.tenancy)
        domain = exactly_one(
            [d for d in domains if d.name.rsplit(":", 1)[-1].upper() == DOMAIN_SUFFIX],
            "Tokyo AD-1",
        )
        networks = all_items(
            self.network.list_vcns, compartment_id=self.tenancy, display_name=VCN
        )
        vcn = exactly_one([n for n in networks if n.lifecycle_state == "AVAILABLE"], VCN)
        subnets = all_items(self.network.list_subnets, compartment_id=self.tenancy, vcn_id=vcn.id)
        subnet = exactly_one(
            [s for s in subnets if s.display_name == SUBNET and s.lifecycle_state == "AVAILABLE"],
            "existing public subnet",
        )
        if subnet.prohibit_public_ip_on_vnic is not False or subnet.availability_domain:
            raise ConfigurationError("The saved subnet must allow public IPs and be regional.")
        if subnet.ipv6_cidr_block or subnet.ipv6_cidr_blocks:
            raise ConfigurationError("This profile expects the original IPv4-only subnet.")

        if image_id:
            image = self.compute.get_image(image_id).data
        else:
            images = all_items(
                self.compute.list_images, compartment_id=self.tenancy, shape=SHAPE,
                display_name=IMAGE,
            )
            image = exactly_one(
                [i for i in images if i.lifecycle_state == "AVAILABLE"],
                f"platform image {IMAGE} (supply --image-id if it has left the image listing)",
            )
        if image.display_name != IMAGE or image.lifecycle_state != "AVAILABLE":
            raise ConfigurationError(f"The image must be the reviewed build {IMAGE}.")
        return Target(self.tenancy, domain.name, subnet.id, image.id, public_key)

    def preflight(self, target):
        children = all_items(
            self.identity.list_compartments,
            compartment_id=self.tenancy,
            compartment_id_in_subtree=True,
            access_level="ANY",
            lifecycle_state="ACTIVE",
        )
        used = 0
        for parent in (self.tenancy, *(compartment.id for compartment in children)):
            instances = all_items(self.compute.list_instances, compartment_id=parent)
            for instance in instances:
                if instance.lifecycle_state == "TERMINATED":
                    continue
                if instance.display_name == NAME or instance.shape == SHAPE:
                    raise ConfigurationError(
                        f"Existing target or A1 instance found ({instance.lifecycle_state}); "
                        "inspect OCI Instances before launching again."
                    )
            boot_volumes = all_items(
                self.storage.list_boot_volumes, availability_domain=target.domain,
                compartment_id=parent,
            )
            volumes = all_items(self.storage.list_volumes, compartment_id=parent)
            for volume in (*boot_volumes, *volumes):
                if volume.lifecycle_state == "TERMINATED":
                    continue
                if not isinstance(volume.size_in_gbs, int) or volume.size_in_gbs <= 0:
                    raise ConfigurationError("A volume size could not be verified.")
                used += volume.size_in_gbs
        if used + BOOT_GB > FREE_STORAGE_GB:
            raise ConfigurationError(
                f"{used} GB already allocated; adding {BOOT_GB} GB would exceed {FREE_STORAGE_GB} GB."
            )
        return used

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


def launch_details(target):
    m = oci.core.models
    plugins = [m.InstanceAgentPluginConfigDetails(name=MONITOR, desired_state="ENABLED")]
    plugins.extend(
        m.InstanceAgentPluginConfigDetails(name=name, desired_state="DISABLED")
        for name in PLUGINS_OFF
    )
    return m.LaunchInstanceDetails(
        compartment_id=target.compartment,
        availability_domain=target.domain,
        display_name=NAME,
        shape=SHAPE,
        shape_config=m.LaunchInstanceShapeConfigDetails(ocpus=OCPUS, memory_in_gbs=MEMORY_GB),
        create_vnic_details=m.CreateVnicDetails(
            subnet_id=target.subnet,
            assign_public_ip=True,
            assign_ipv6_ip=False,
            assign_private_dns_record=True,
        ),
        source_details=m.InstanceSourceViaImageDetails(
            source_type="image",
            image_id=target.image,
            boot_volume_size_in_gbs=BOOT_GB,
            boot_volume_vpus_per_gb=10,
        ),
        metadata={"ssh_authorized_keys": target.public_key},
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
    return hashlib.sha256(
        json.dumps(oci.util.to_dict(details), sort_keys=True).encode("utf-8")
    ).hexdigest()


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
    if not isinstance(state, dict) or state.get("signature") != signature:
        raise ConfigurationError(
            "The local state belongs to another launch request. Inspect it and the OCI console."
        )
    return state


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


def wait_until_ready(oracle, target, instance_id):
    # Submission already succeeded. Any later errors must leave this ID intact.
    deadline = time.monotonic() + 20 * 60
    while time.monotonic() < deadline:
        instance = oracle.compute.get_instance(instance_id).data
        if instance.lifecycle_state == "RUNNING":
            ip = oracle.public_ipv4(target, instance_id)
            if ip:
                log(f"RUNNING. Public IPv4: {ip}. SSH username: ubuntu.")
                return
        elif instance.lifecycle_state not in {"PROVISIONING", "STARTING", "CREATING_IMAGE"}:
            raise ConfigurationError(f"Instance is {instance.lifecycle_state}; check the OCI console.")
        time.sleep(10)
    raise ConfigurationError("Instance accepted, but RUNNING with a public IP was not verified yet.")


def run(oracle, target, details, path, interval):
    signature = request_signature(details)
    with exclusive_state(path):
        state = read_state(path, signature)
        if state.get("instance_id"):
            log("A previous launch was accepted; checking its status.")
            wait_until_ready(oracle, target, state["instance_id"])
            return

        backoff = interval
        attempt = 0
        while True:
            used = oracle.preflight(target)
            if not state.get("token"):
                state.update(token=uuid.uuid4().hex, token_time=time.time())
                save_state(path, state)
            if time.time() - state["token_time"] >= TOKEN_MAX_AGE:
                raise ConfigurationError(
                    "A previous request remains unresolved and its retry token is expiring. "
                    "Inspect OCI Instances before removing the local state file."
                )

            attempt += 1
            log(f"Attempt {attempt}: {REGION} AD-1, {OCPUS} OCPU, {MEMORY_GB} GB RAM, "
                f"{BOOT_GB} GB boot ({used} GB already allocated).")
            try:
                result = oracle.compute.launch_instance(
                    details, opc_retry_token=state["token"], retry_strategy=NO_RETRY
                ).data
            except oci.exceptions.ServiceError as exc:
                if capacity_error(exc):
                    state.pop("token")
                    state.pop("token_time")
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
                wait_until_ready(oracle, target, result.id)
                return
            time.sleep(delay + random.uniform(0, min(delay * 0.1, 30)))


def positive_seconds(value):
    seconds = int(value)
    if seconds <= 0:
        raise argparse.ArgumentTypeError("seconds must be positive")
    return seconds


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "run"), help="plan only reads resources; run can launch")
    parser.add_argument("--ssh-public-key", required=True, help="path to your OpenSSH .pub file")
    parser.add_argument("--oci-config", default="~/.oci/config")
    parser.add_argument("--profile", default="DEFAULT")
    parser.add_argument("--image-id", help="OCID of the same reviewed image, if omitted from the list")
    parser.add_argument("--interval", type=positive_seconds, default=300, help="retry interval in seconds")
    parser.add_argument("--state-file", default="~/.local/state/oci-tokyo-a1-retry/state.json")
    args = parser.parse_args()
    try:
        key = read_public_key(args.ssh_public_key)
        config = oci.config.from_file(file_location=args.oci_config, profile_name=args.profile)
        oracle = Oracle(config)
        target = oracle.resolve(key, args.image_id)
        details = launch_details(target)
        log(f"{NAME} · {REGION}/AD-1 · {SHAPE} · {IMAGE} · {OCPUS} OCPU / {MEMORY_GB} GB RAM")
        log(f"{BOOT_GB} GB boot, {VCN}/{SUBNET}, public IPv4, only instance monitoring enabled.")
        if args.mode == "plan":
            used = oracle.preflight(target)
            log(f"Read-only plan passed. Storage after creation: {used + BOOT_GB}/{FREE_STORAGE_GB} GB.")
        else:
            run(oracle, target, details, Path(args.state_file).expanduser(), args.interval)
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
