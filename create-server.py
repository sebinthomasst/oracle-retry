"""Creates the Life OS server on Oracle Cloud's Always Free tier, retrying until Oracle has room.

Free ARM capacity is often exhausted ("Out of host capacity"); this asks again every few minutes and stops
as soon as the server exists. It never asks for more than the free allowance (VM.Standard.A1.Flex, at most
2 OCPUs and 12 GB), and it reuses the network and server if they already exist, so running it twice is safe.

Needs an Oracle API key in ~/.oci/config (docs/DEPLOYMENT.md, step 2). Run from the repository root:

    uv run --no-project --with oci python -I infra/oracle/create-server.py
    uv run --no-project --with oci python -I infra/oracle/create-server.py --once   (a single try)
    ... create-server.py --for 8    (keep trying for 8 minutes, as the GitHub schedule does)

It also runs on a schedule from GitHub, so the Mac can sleep (infra/oracle/github/README.md). There the SSH
public key comes from LIFEOS_SSH_PUBKEY. Exit codes: 0 the server exists, 2 still no room, 1 anything else.

It prints only resource names, states and the server's public address; nothing secret.
"""

from __future__ import annotations

import argparse
import os
import random
import subprocess  # nosec B404: only macOS's fixed notification command
import sys
import time
from datetime import datetime
from pathlib import Path

import oci

NAME = "lifeos"
SHAPE = "VM.Standard.A1.Flex"
SIZES = [(2, 12), (1, 6)]  # tried in this order each round; both within the Always Free allowance
FREE_OCPUS, FREE_GB = 2, 12
PUBKEY = Path.home() / ".ssh" / "lifeos_ed25519.pub"
CAPACITY = ("out of host capacity", "out of capacity")


def log(msg: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}", flush=True)


def notify(msg: str) -> None:
    if sys.platform == "darwin":
        script = f'display notification "{msg}" with title "Life OS" sound name "Glass"'
        subprocess.run(["/usr/bin/osascript", "-e", script], check=False)  # nosec B603


def network(cfg: dict, compartment: str) -> str:
    """Returns the public subnet's id, creating the network once."""
    vn = oci.core.VirtualNetworkClient(cfg)
    vcns = [v for v in vn.list_vcns(compartment).data if v.display_name == f"{NAME}-vcn"]
    if vcns:
        vcn = vcns[0]
    else:
        log("creating the network")
        vcn = vn.create_vcn(
            oci.core.models.CreateVcnDetails(
                compartment_id=compartment, display_name=f"{NAME}-vcn", cidr_blocks=["10.0.0.0/16"], dns_label=NAME
            )
        ).data
        oci.wait_until(vn, vn.get_vcn(vcn.id), "lifecycle_state", "AVAILABLE")
    gws = vn.list_internet_gateways(compartment, vcn_id=vcn.id).data
    gw = gws[0] if gws else vn.create_internet_gateway(
        oci.core.models.CreateInternetGatewayDetails(
            compartment_id=compartment, vcn_id=vcn.id, is_enabled=True, display_name=f"{NAME}-gateway"
        )
    ).data
    routes = vn.get_route_table(vcn.default_route_table_id).data
    if not any(r.destination == "0.0.0.0/0" for r in routes.route_rules):
        rule = oci.core.models.RouteRule(
            destination="0.0.0.0/0", destination_type="CIDR_BLOCK", network_entity_id=gw.id
        )
        vn.update_route_table(
            routes.id, oci.core.models.UpdateRouteTableDetails(route_rules=[*routes.route_rules, rule])
        )
    subnets = [s for s in vn.list_subnets(compartment, vcn_id=vcn.id).data if s.display_name == f"{NAME}-subnet"]
    if subnets:
        return subnets[0].id
    sub = vn.create_subnet(
        oci.core.models.CreateSubnetDetails(
            compartment_id=compartment,
            vcn_id=vcn.id,
            display_name=f"{NAME}-subnet",
            cidr_block="10.0.0.0/24",
            dns_label="main",
            prohibit_public_ip_on_vnic=False,
        )
    ).data
    oci.wait_until(vn, vn.get_subnet(sub.id), "lifecycle_state", "AVAILABLE")
    return sub.id


def existing(compute: oci.core.ComputeClient, compartment: str):
    for i in compute.list_instances(compartment, display_name=NAME).data:
        if i.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return i
    return None


def public_ip(cfg: dict, compartment: str, instance_id: str) -> str | None:
    compute = oci.core.ComputeClient(cfg)
    vn = oci.core.VirtualNetworkClient(cfg)
    for att in compute.list_vnic_attachments(compartment, instance_id=instance_id).data:
        ip = vn.get_vnic(att.vnic_id).data.public_ip
        if ip:
            return ip
    return None


def shown(ip: str | None) -> str:
    """The address, except in GitHub's run logs, which anyone can read in a public repository."""
    if os.environ.get("GITHUB_ACTIONS"):
        return "(hidden here: run this script on your Mac to see it)"
    return str(ip)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--once", action="store_true", help="try once and stop")
    ap.add_argument("--every", type=int, default=90, help="seconds between requests (default 90)")
    ap.add_argument("--for", dest="minutes", type=float, help="keep trying for this many minutes, then stop")
    args = ap.parse_args()

    deadline = time.monotonic() + args.minutes * 60 if args.minutes else None
    cfg = oci.config.from_file()
    oci.config.validate_config(cfg)
    compartment = cfg["tenancy"]
    identity = oci.identity.IdentityClient(cfg)
    compute = oci.core.ComputeClient(cfg)

    if inst := existing(compute, compartment):
        log(f"server already exists: {inst.lifecycle_state}, {inst.shape_config.ocpus:g} OCPU, "
            f"{inst.shape_config.memory_in_gbs:g} GB, public address {shown(public_ip(cfg, compartment, inst.id))}")
        return 0

    ads = [a.name for a in identity.list_availability_domains(compartment).data]
    images = compute.list_images(
        compartment, operating_system="Canonical Ubuntu", operating_system_version="24.04", shape=SHAPE,
        sort_by="TIMECREATED", sort_order="DESC",
    ).data
    image = next(i for i in images if "Minimal" not in i.display_name)
    subnet = network(cfg, compartment)
    key = os.environ.get("LIFEOS_SSH_PUBKEY", "").strip() or PUBKEY.read_text().strip()
    if not key.startswith("ssh-"):
        log("the SSH public key is missing")
        return 1
    log(f"image {image.display_name}; {len(ads)} availability domain(s)")

    # One request at a time, alternating sizes: Oracle answers back-to-back requests from a free account
    # with "slow down" rather than a real capacity answer.
    choices = [(ad, size) for ad in ads for size in SIZES]
    tries = 0
    start = int(time.time() // 600)  # short scheduled runs each start on a different size
    while True:
        if deadline and time.monotonic() > deadline:
            log(f"stopping after {tries} tries; the next run carries on")
            return 2
        ad, (ocpus, gb) = choices[(start + tries) % len(choices)]
        if ocpus > FREE_OCPUS or gb > FREE_GB:  # never past the free allowance
            log(f"refusing {ocpus} OCPU / {gb} GB: more than the free allowance")
            return 1
        tries += 1
        try:
            if tries % len(choices) == 1 and (inst := existing(compute, compartment)):
                log(f"server exists: {inst.lifecycle_state}")  # a try that lost its answer may have worked
                return 0
            inst = compute.launch_instance(
                oci.core.models.LaunchInstanceDetails(
                    compartment_id=compartment,
                    availability_domain=ad,
                    display_name=NAME,
                    shape=SHAPE,
                    shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=ocpus, memory_in_gbs=gb),
                    source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=image.id),
                    create_vnic_details=oci.core.models.CreateVnicDetails(
                        subnet_id=subnet, assign_public_ip=True, hostname_label=NAME
                    ),
                    metadata={"ssh_authorized_keys": key},
                )
            ).data
        except (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout) as e:
            # No connection (Wi-Fi drop, sleep): the request never reached Oracle. Wait and go on.
            log(f"try {tries}: no connection ({type(e).__name__}); waiting")
            time.sleep(120)
            continue
        except oci.exceptions.ServiceError as e:
            msg = (e.message or "").lower()
            if e.status == 429 or e.code == "TooManyRequests":
                log(f"try {tries}: Oracle asked to slow down")
                tries -= 1  # the same size again, after a longer wait
                time.sleep(120)
                continue
            if e.status == 500 and any(c in msg for c in CAPACITY):
                log(f"try {tries}: no room for {ocpus} OCPU / {gb} GB")
                if args.once and tries >= len(choices):
                    return 2
                time.sleep(args.every + random.randint(0, 30))  # nosec B311: jitter, not security
                continue
            log(f"try {tries}: stopped on an unexpected error: {e.status} {e.code}")
            return 1
        log(f"created with {ocpus} OCPU / {gb} GB; waiting for it to start")
        oci.wait_until(compute, compute.get_instance(inst.id), "lifecycle_state", "RUNNING", max_wait_seconds=900)
        ip = public_ip(cfg, compartment, inst.id)
        log(f"RUNNING. Public address: {shown(ip)}")
        notify(f"Oracle server created ({ocpus} OCPU, {gb} GB)")
        return 0

if __name__ == "__main__":
    sys.exit(main())
