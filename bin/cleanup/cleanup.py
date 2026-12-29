# Copyright 2021 gRPC authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Clean up resources created by the tests.

This is intended as a tool to delete leaked resources from old tests.

Typical usage examples:

python3 -m bin.cleanup.cleanup \
    --project=grpc-testing \
    --network=default-vpc \
    --kube_context=gke_grpc-testing_us-central1-a_psm-interop-security
"""
import dataclasses
import datetime
import functools
import json
import logging
import os
import re
import subprocess
import sys
from typing import Any, Callable, List, Optional

from absl import app
from absl import flags
import dateutil.parser
from googleapiclient import errors

from framework import xds_flags
from framework import xds_k8s_flags
from framework.helpers import retryers
from framework.infrastructure import gcp
from framework.infrastructure import k8s
from framework.infrastructure import traffic_director
from framework.test_app.runners.k8s import gamma_server_runner
from framework.test_app.runners.k8s import k8s_xds_client_runner
from framework.test_app.runners.k8s import k8s_xds_server_runner

logger = logging.getLogger(__name__)
Json = Any
_KubernetesClientRunner = k8s_xds_client_runner.KubernetesClientRunner
_KubernetesServerRunner = k8s_xds_server_runner.KubernetesServerRunner
_GammaServerRunner = gamma_server_runner.GammaServerRunner
_ClientDeploymentArgs = k8s_xds_client_runner.ClientDeploymentArgs
_ServerDeploymentArgs = k8s_xds_server_runner.ServerDeploymentArgs

GCLOUD = os.environ.get("GCLOUD", "gcloud")
GCLOUD_CMD_TIMEOUT_S = datetime.timedelta(seconds=5).total_seconds()

# Skip known k8s system namespaces.
K8S_PROTECTED_NAMESPACES = {
    "default",
    "gke-managed-system",
    "kube-node-lease",
    "kube-public",
    "kube-system",
}

# TODO(sergiitk): these should be flags.
LEGACY_DRIVER_ZONE = "us-central1-a"
LEGACY_DRIVER_SECONDARY_ZONE = "us-west1-b"

PSM_INTEROP_PREFIX = "psm-interop"  # Prefix for gke resources to delete.
GAMMA_PREFIX = "psm-csm"  # Prefix for csm gke resources to delete.
URL_MAP_TEST_PREFIX = (
    "interop-psm-url-map"  # Prefix for url-map test resources to delete.
)

KEEP_PERIOD_HOURS = flags.DEFINE_integer(
    "keep_hours",
    default=48,
    help=(
        "number of hours for a resource to keep. Resources older than this will"
        " be deleted. Default is 48 hours (2 days)"
    ),
)
DRY_RUN = flags.DEFINE_bool(
    "dry_run",
    default=False,
    help="dry run, print resources but do not perform deletion",
)
TD_RESOURCE_PREFIXES = flags.DEFINE_list(
    "td_resource_prefixes",
    default=[PSM_INTEROP_PREFIX],
    help=(
        "a comma-separated list of prefixes for which the leaked TD resources"
        " will be deleted"
    ),
)
TD_REGIONS = flags.DEFINE_list(
    "td_regions",
    default=[],
    help=(
        "Opt in to regional AppNet cleanup before global TD cleanup. "
        "Comma-separated regions, e.g. us-west1."
    ),
)
flags.register_validator(
    "td_regions",
    lambda regions: all(
        re.fullmatch(r"[a-z]+(?:-[a-z]+)+[0-9]+", region) for region in regions
    ),
    message="Expected Compute regions, not zones or global",
)
SERVER_PREFIXES = flags.DEFINE_list(
    "server_prefixes",
    default=[PSM_INTEROP_PREFIX, GAMMA_PREFIX],
    help=(
        "a comma-separated list of prefixes for which the leaked servers will"
        " be deleted"
    ),
)
CLIENT_PREFIXES = flags.DEFINE_list(
    "client_prefixes",
    default=[
        PSM_INTEROP_PREFIX,
        URL_MAP_TEST_PREFIX,
        GAMMA_PREFIX,
    ],
    help=(
        "a comma-separated list of prefixes for which the leaked clients will"
        " be deleted"
    ),
)
MODE = flags.DEFINE_enum(
    "mode",
    default="td",
    enum_values=["k8s", "td", "td_no_legacy"],
    help="Mode: Kubernetes or Traffic Director",
)
SECONDARY = flags.DEFINE_bool(
    "secondary",
    default=False,
    help="Cleanup secondary (alternative) resources",
)

# The cleanup script performs some API calls directly, so some flags normally
# required to configure framework properly, are not needed here.
flags.FLAGS.set_default("resource_prefix", "ignored-by-cleanup")
flags.FLAGS.set_default("td_bootstrap_image", "ignored-by-cleanup")
flags.FLAGS.set_default("server_image", "ignored-by-cleanup")
flags.FLAGS.set_default("client_image", "ignored-by-cleanup")


@dataclasses.dataclass(eq=False)
class CleanupResult:
    error_count: int = 0
    error_messages: List[str] = dataclasses.field(default_factory=list)

    def add_error(self, msg: str):
        self.error_count += 1
        self.error_messages.append(f"  {self.error_count}. {msg}")

    def format_messages(self):
        return "\n".join(self.error_messages)


@dataclasses.dataclass(frozen=True)
class K8sResourceRule:
    # regex to match
    expression: str
    # function to delete the resource
    cleanup_ns_fn: Callable


# Global state, holding the result of the whole operation.
_CLEANUP_RESULT = CleanupResult()
KEEP_CONFIG: dict[str, dict[str, list[str]]] = {}


def load_keep_config() -> None:
    json_path = os.path.realpath(
        os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "keep_xds_interop_resources.json",
        )
    )
    with open(json_path, "r") as f:
        config = json.load(f)
        KEEP_CONFIG.clear()
        KEEP_CONFIG.update(config)
        logging.debug(
            "Resource keep config loaded: %s", json.dumps(KEEP_CONFIG, indent=2)
        )


def is_marked_as_keep_gce(suffix: str) -> bool:
    return suffix in KEEP_CONFIG["gce_framework"]["suffix"]


def is_marked_as_keep_gke(suffix: str) -> bool:
    return suffix in KEEP_CONFIG["gke_framework"]["suffix"]


@functools.lru_cache()
def get_expire_timestamp() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        hours=KEEP_PERIOD_HOURS.value
    )


def exec_gcloud(project: str, *cmds: str) -> Json:
    cmds = [GCLOUD, "--project", project, "--quiet"] + list(cmds)
    if "list" in cmds:
        # Add arguments to shape the list output
        cmds.extend(
            [
                "--format",
                "json",
                "--filter",
                f"creationTimestamp <= {get_expire_timestamp().isoformat()}",
            ]
        )
    # Executing the gcloud command
    logging.debug("Executing: %s", " ".join(cmds))
    proc = subprocess.Popen(
        cmds, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    # NOTE(lidiz) the gcloud subprocess won't return unless its output is read
    stdout = proc.stdout.read()
    stderr = proc.stderr.read()
    try:
        returncode = proc.wait(timeout=GCLOUD_CMD_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        logging.error("> Timeout executing cmd [%s]", " ".join(cmds))
        return None
    if returncode:
        logging.error(
            "> Failed to execute cmd [%s], returned %d, stderr: %s",
            " ".join(cmds),
            returncode,
            stderr,
        )
        return None
    if stdout:
        return json.loads(stdout)
    return None


def cleanup_legacy_driver_resources(
    *, project: str, suffix: str, dry_run: bool = False, **kwargs
):
    """Removing GCP resources created by run_xds_tests.py."""
    # Unused, but kept for compatibility with cleanup_td_for_gke.
    del kwargs
    if dry_run:
        logging.info(
            "----- [Dry Run] Would remove run_xds_tests.py resources "
            "with suffix [%s]",
            suffix,
        )
        return
    logging.info(
        "----- Removing run_xds_tests.py resources with suffix [%s]", suffix
    )
    exec_gcloud(
        project,
        "compute",
        "forwarding-rules",
        "delete",
        f"test-forwarding-rule{suffix}",
        "--global",
    )
    exec_gcloud(
        project,
        "compute",
        "target-http-proxies",
        "delete",
        f"test-target-proxy{suffix}",
    )
    exec_gcloud(
        project,
        "alpha",
        "compute",
        "target-grpc-proxies",
        "delete",
        f"test-target-proxy{suffix}",
    )
    exec_gcloud(project, "compute", "url-maps", "delete", f"test-map{suffix}")
    exec_gcloud(
        project,
        "compute",
        "backend-services",
        "delete",
        f"test-backend-service{suffix}",
        "--global",
    )
    exec_gcloud(
        project,
        "compute",
        "backend-services",
        "delete",
        f"test-backend-service-alternate{suffix}",
        "--global",
    )
    exec_gcloud(
        project,
        "compute",
        "backend-services",
        "delete",
        f"test-backend-service-extra{suffix}",
        "--global",
    )
    exec_gcloud(
        project,
        "compute",
        "backend-services",
        "delete",
        f"test-backend-service-more-extra{suffix}",
        "--global",
    )
    exec_gcloud(
        project, "compute", "firewall-rules", "delete", f"test-fw-rule{suffix}"
    )
    exec_gcloud(
        project, "compute", "health-checks", "delete", f"test-hc{suffix}"
    )
    exec_gcloud(
        project,
        "compute",
        "instance-groups",
        "managed",
        "delete",
        f"test-ig{suffix}",
        "--zone",
        LEGACY_DRIVER_ZONE,
    )
    exec_gcloud(
        project,
        "compute",
        "instance-groups",
        "managed",
        "delete",
        f"test-ig-same-zone{suffix}",
        "--zone",
        LEGACY_DRIVER_ZONE,
    )
    exec_gcloud(
        project,
        "compute",
        "instance-groups",
        "managed",
        "delete",
        f"test-ig-secondary-zone{suffix}",
        "--zone",
        LEGACY_DRIVER_SECONDARY_ZONE,
    )
    exec_gcloud(
        project,
        "compute",
        "instance-templates",
        "delete",
        f"test-template{suffix}",
    )


def _get_if_present(
    resource_client: gcp.api.GcpProjectApiResource, request
) -> Optional[dict[str, Any]]:
    retryer = resource_client._get_api_retryer()
    try:
        return retryer(request.execute, num_retries=0)
    except errors.HttpError as error:
        if error.resp and error.resp.status == 404:
            return None
        raise


def _delete_and_verify(
    resource_client: gcp.api.GcpProjectApiResource, resource, delete, fetch
) -> None:
    # The API wrappers may log and return on deletion errors, so verify
    # absence before removing dependencies.
    if resource is not None:
        delete(force=True)
        if _get_if_present(resource_client, fetch()) is not None:
            raise RuntimeError(
                f"Resource still present: {resource.get('name', '<unknown>')}"
            )


def _canonical_health_check_path(url: Any) -> Optional[str]:
    if not isinstance(url, str):
        return None
    match = re.fullmatch(
        r"https://[^/]+(?:/compute/[^/]+)?"
        r"(/projects/[^/]+/global/healthChecks/[^/]+)",
        url,
    )
    return match.group(1) if match else None


def _parse_resource_timestamp(
    resource: dict[str, Any], field: str, resource_name: str
) -> datetime.datetime:
    raw = resource.get(field)
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"Missing or invalid {field} on {resource_name}")
    try:
        parsed = dateutil.parser.isoparse(raw)
    except (ValueError, TypeError) as err:
        raise ValueError(f"Invalid {field} {raw!r} on {resource_name}") from err
    if parsed.tzinfo is None:
        raise ValueError(f"Timezone-naive {field} {raw!r} on {resource_name}")
    return parsed


def _validate_regional_backend_negs(
    td: traffic_director.TrafficDirectorAppNetManager,
    backend: dict[str, Any],
    backend_name: str,
) -> None:
    backends = backend.get("backends")
    if backends is None:
        return
    if not isinstance(backends, list):
        raise ValueError(
            f"Unexpected backends field on {td.region}/{backend_name}"
        )
    neg_pattern = re.compile(
        rf"^https://[^/]+(?:/compute/[^/]+)?/projects/"
        rf"{re.escape(td.project)}/zones/{re.escape(td.region)}-[a-z0-9-]+/"
        rf"networkEndpointGroups/{re.escape(td.resource_prefix)}-server-"
        rf"{re.escape(td.resource_suffix)}(?:-[a-z0-9-]+)?$"
    )
    for entry in backends:
        group = entry.get("group") if isinstance(entry, dict) else None
        if not isinstance(group, str) or not neg_pattern.fullmatch(group):
            raise ValueError(
                f"Unexpected backend group {group!r} on "
                f"{td.region}/{backend_name}"
            )


def _extract_grpc_route_destinations(
    route: dict[str, Any], route_name: str
) -> List[str]:
    rules = route.get("rules")
    if not isinstance(rules, list) or len(rules) != 1:
        raise ValueError(f"Unexpected route rules on {route_name}")
    rule = rules[0]
    action = rule.get("action") if isinstance(rule, dict) else None
    destinations = (
        action.get("destinations") if isinstance(action, dict) else None
    )
    if not isinstance(destinations, list) or not destinations:
        raise ValueError(f"Unexpected route destinations on {route_name}")
    service_names: List[str] = []
    for dest in destinations:
        service_name = (
            dest.get("serviceName") if isinstance(dest, dict) else None
        )
        if not isinstance(service_name, str) or not service_name:
            raise ValueError(f"Unexpected route destination on {route_name}")
        service_names.append(service_name)
    return service_names


def _validate_regional_backend(
    td: traffic_director.TrafficDirectorAppNetManager,
    backend: dict[str, Any],
    backend_name: str,
    health_check_path: str,
    cutoff: datetime.datetime,
) -> None:
    backend_hcs = backend.get("healthChecks")
    if (
        not isinstance(backend_hcs, list)
        or [_canonical_health_check_path(u) for u in backend_hcs]
        != [health_check_path]
        or backend.get("loadBalancingScheme") != "INTERNAL_SELF_MANAGED"
        or backend.get("protocol") != "GRPC"
        or _parse_resource_timestamp(
            backend, "creationTimestamp", f"{td.region}/{backend_name}"
        )
        > cutoff
    ):
        raise ValueError(
            f"Unexpected or recent backend {td.region}/{backend_name}"
        )
    _validate_regional_backend_negs(td, backend, backend_name)


def _validate_regional_route_and_mesh(
    *,
    route: Optional[dict[str, Any]],
    mesh: Optional[dict[str, Any]],
    route_name: str,
    mesh_name: str,
    destination: str,
    cutoff: datetime.datetime,
) -> None:
    if route is not None:
        if (
            route.get("meshes") != [mesh_name]
            or route.get("gateways")
            or _extract_grpc_route_destinations(route, route_name)
            != [destination]
            or _parse_resource_timestamp(route, "createTime", route_name)
            > cutoff
        ):
            raise ValueError(f"Unexpected or recent route {route_name}")
    if mesh is not None:
        # NetworkServices Mesh resources do not expose a `routes` field;
        # server-side referential integrity blocks deleting a mesh still in
        # use by another route, and _delete_and_verify stops before removing
        # the backend service.
        if (
            mesh.get("name") != mesh_name
            or _parse_resource_timestamp(mesh, "createTime", mesh_name) > cutoff
        ):
            raise ValueError(f"Unexpected or recent mesh {mesh_name}")


def _cleanup_regional_appnet(
    td: traffic_director.TrafficDirectorAppNetManager,
    health_check_path: str,
    *,
    dry_run: bool = False,
) -> None:
    """Remove only the regional resources created by AppNetTest.test_ping_pong.

    The expired health check is global. A same-named regional backend alone
    is not evidence that it belongs to this test. Verify the reference,
    attached NEGs, and resource ages before making any changes in the region.
    """
    backend_name = td.make_resource_name(td.BACKEND_SERVICE_NAME)
    get_backend = functools.partial(
        td.compute.api.regionBackendServices().get,
        project=td.project,
        region=td.region,
        backendService=backend_name,
    )
    backend = _get_if_present(td.compute, get_backend())
    if backend is None:
        return
    cutoff = get_expire_timestamp()
    _validate_regional_backend(
        td, backend, backend_name, health_check_path, cutoff
    )

    parent = td.netsvc.parent(td.region)
    mesh_name = f"{parent}/meshes/{td.make_resource_name(td.MESH_NAME)}"
    route_name = (
        f"{parent}/grpcRoutes/{td.make_resource_name(td.GRPC_ROUTE_NAME)}"
    )
    locations = td.netsvc.api.projects().locations()
    get_route = functools.partial(locations.grpcRoutes().get, name=route_name)
    get_mesh = functools.partial(locations.meshes().get, name=mesh_name)
    route = _get_if_present(td.netsvc, get_route())
    mesh = _get_if_present(td.netsvc, get_mesh())
    _validate_regional_route_and_mesh(
        route=route,
        mesh=mesh,
        route_name=route_name,
        mesh_name=mesh_name,
        destination=f"{parent}/backendServices/{backend_name}",
        cutoff=cutoff,
    )

    if dry_run:
        logger.info(
            "----- [Dry Run] Would delete regional AppNet resources in %s: "
            "grpc_route=%s, mesh=%s, backend_service=%s",
            td.region,
            route_name if route is not None else "<absent>",
            mesh_name if mesh is not None else "<absent>",
            backend_name,
        )
        return

    # The general cleanup(force=True) also targets global resources.
    _delete_and_verify(td.netsvc, route, td.delete_grpc_route, get_route)
    _delete_and_verify(td.netsvc, mesh, td.delete_mesh, get_mesh)
    _delete_and_verify(
        td.compute, backend, td.delete_backend_service, get_backend
    )


def _cleanup_regional_appnet_for_regions(
    *,
    gcp_api_manager: gcp.api.GcpApiManager,
    project: str,
    prefix: str,
    suffix: str,
    network: str,
    health_check_url: Optional[str],
    compute_api_version: str,
    dry_run: bool,
) -> None:
    expected_hc_path = (
        f"/projects/{project}/global/healthChecks/"
        f"{prefix}-health-check-{suffix}"
    )
    health_check_path = _canonical_health_check_path(health_check_url)
    if health_check_path != expected_hc_path:
        raise ValueError("Regional cleanup requires a health check selfLink")
    for region in dict.fromkeys(TD_REGIONS.value):
        regional_td = traffic_director.TrafficDirectorAppNetManager(
            gcp_api_manager,
            project=project,
            network=network,
            resource_prefix=prefix,
            resource_suffix=suffix,
            compute_api_version=compute_api_version,
            xds_server_region=region,
        )
        _cleanup_regional_appnet(
            regional_td, health_check_path, dry_run=dry_run
        )


def cleanup_td_for_gke(
    *,
    project,
    prefix,
    suffix,
    network,
    health_check_url: Optional[str] = None,
    enable_dualstack: bool = False,
    compute_api_version: str = "v1",
    dry_run: bool = False,
):
    """Clean regional dependencies before the global health check."""
    gcp_api_manager = gcp.api.GcpApiManager()
    if TD_REGIONS.value and re.fullmatch(
        r"[0-9]{8}-[0-9]{4}-[a-z0-9]{5}", suffix
    ):
        _cleanup_regional_appnet_for_regions(
            gcp_api_manager=gcp_api_manager,
            project=project,
            prefix=prefix,
            suffix=suffix,
            network=network,
            health_check_url=health_check_url,
            compute_api_version=compute_api_version,
            dry_run=dry_run,
        )

    if dry_run:
        logger.info(
            "----- [Dry Run] Would remove global TD resources for gke, "
            "prefix %s, suffix %s",
            prefix,
            suffix,
        )
        return

    plain_td = traffic_director.TrafficDirectorManager(
        gcp_api_manager,
        project=project,
        network=network,
        resource_prefix=prefix,
        resource_suffix=suffix,
        enable_dualstack=enable_dualstack,
        compute_api_version=compute_api_version,
    )
    security_td = traffic_director.TrafficDirectorSecureManager(
        gcp_api_manager,
        project=project,
        network=network,
        resource_prefix=prefix,
        resource_suffix=suffix,
        enable_dualstack=enable_dualstack,
        compute_api_version=compute_api_version,
    )
    appnet_td = traffic_director.TrafficDirectorAppNetManager(
        gcp_api_manager,
        project=project,
        network=network,
        resource_prefix=prefix,
        resource_suffix=suffix,
        enable_dualstack=enable_dualstack,
        compute_api_version=compute_api_version,
    )

    logger.info(
        "----- Removing traffic director for gke, prefix %s, suffix %s",
        prefix,
        suffix,
    )
    logger.info(
        "--- Cleaning up %s resources...", security_td.__class__.__name__
    )
    security_td.cleanup(force=True)
    logger.info("--- Cleaning up %s resources...", appnet_td.__class__.__name__)
    appnet_td.cleanup(force=True)
    logger.info("--- Cleaning up %s resources...", plain_td.__class__.__name__)
    plain_td.cleanup(force=True)


# cleanup_client creates a client runner, and calls its cleanup() method.
def cleanup_client(
    project,
    network,
    k8s_api_manager,
    client_namespace,
    gcp_api_manager,
    gcp_service_account,
    *,
    suffix: Optional[str] = "",
    enable_dualstack: bool = False,
):
    deployment_name = xds_flags.CLIENT_NAME.value
    if suffix:
        deployment_name = f"{deployment_name}-{suffix}"

    ns = k8s.KubernetesNamespace(k8s_api_manager, client_namespace)
    # Shorten the timeout to avoid waiting for the stuck namespaces.
    # Normal ns deletion during the cleanup takes less two minutes.
    ns.wait_for_namespace_deleted_timeout_sec = 5 * 60
    client_runner = _KubernetesClientRunner(
        k8s_namespace=ns,
        deployment_name=deployment_name,
        gcp_project=project,
        network=network,
        gcp_service_account=gcp_service_account,
        gcp_api_manager=gcp_api_manager,
        image_name="",
        td_bootstrap_image="",
        deployment_args=_ClientDeploymentArgs(
            enable_dualstack=enable_dualstack,
        ),
    )

    logger.info("Cleanup client")
    try:
        client_runner.cleanup(force=True, force_namespace=True)
    except retryers.RetryError as err:
        logger.error(
            "Timeout waiting for namespace %s deletion. "
            "Failed resource status:\n\n%s",
            ns.name,
            ns.pretty_format_status(err.result()),
        )
        raise


# cleanup_gamma_server creates a server runner, and calls its cleanup() method.
def cleanup_gamma_server(
    project,
    network,
    k8s_api_manager,
    server_namespace,
    gcp_api_manager,
    gcp_service_account,
    *,
    suffix: Optional[str] = "",
    enable_dualstack: bool = False,
):
    deployment_name = xds_flags.SERVER_NAME.value
    if suffix:
        deployment_name = f"{deployment_name}-{suffix}"

    ns = k8s.KubernetesNamespace(k8s_api_manager, server_namespace)
    # Shorten the timeout to avoid waiting for the stuck namespaces.
    # Normal ns deletion during the cleanup takes less two minutes.
    ns.wait_for_namespace_deleted_timeout_sec = 5 * 60
    server_runner = _GammaServerRunner(
        k8s_namespace=ns,
        deployment_name=deployment_name,
        gcp_project=project,
        network=network,
        gcp_service_account=gcp_service_account,
        gcp_api_manager=gcp_api_manager,
        image_name="",
        td_bootstrap_image="",
        frontend_service_name=(
            f"{xds_flags.RESOURCE_PREFIX.value}-"
            f"{xds_flags.RESOURCE_SUFFIX.value}"
        ),
    )

    logger.info("Cleanup gamma server")
    try:
        server_runner.cleanup(force=True, force_namespace=True)
    except retryers.RetryError as err:
        logger.error(
            "Timeout waiting for namespace %s deletion. "
            "Failed resource status:\n\n%s",
            ns.name,
            ns.pretty_format_status(err.result()),
        )
        raise


# cleanup_server creates a server runner, and calls its cleanup() method.
def cleanup_server(
    project,
    network,
    k8s_api_manager,
    server_namespace,
    gcp_api_manager,
    gcp_service_account,
    *,
    suffix: Optional[str] = "",
    enable_dualstack: bool = False,
):
    deployment_name = xds_flags.SERVER_NAME.value
    if suffix:
        deployment_name = f"{deployment_name}-{suffix}"

    ns = k8s.KubernetesNamespace(k8s_api_manager, server_namespace)
    # Shorten the timeout to avoid waiting for the stuck namespaces.
    # Normal ns deletion during the cleanup takes less two minutes.
    ns.wait_for_namespace_deleted_timeout_sec = 5 * 60
    runner_args = dict(
        deployment_args=_ServerDeploymentArgs(
            enable_dualstack=enable_dualstack
        ),
    )
    server_runner = _KubernetesServerRunner(
        k8s_namespace=ns,
        deployment_name=deployment_name,
        gcp_project=project,
        network=network,
        gcp_service_account=gcp_service_account,
        gcp_api_manager=gcp_api_manager,
        image_name="",
        td_bootstrap_image="",
        **runner_args,
    )

    logger.info("Cleanup server")
    try:
        server_runner.cleanup(force=True, force_namespace=True)
    except retryers.RetryError as err:
        logger.error(
            "Timeout waiting for namespace %s deletion. "
            "Failed resource status:\n\n%s",
            ns.name,
            ns.pretty_format_status(err.result()),
        )
        raise


def _delete_leaked_td_resource(
    *,
    dry_run: bool,
    td_resource_rules,
    project: str,
    network: str,
    resource: dict[str, Any],
    enable_dualstack: bool,
    compute_api_version: str,
) -> None:
    resource_name = resource["name"]
    logger.info("-----")
    logger.info("----- Cleaning up resource %s", resource_name)
    for regex, resource_prefix, keep, remove_fn in td_resource_rules:
        result = re.search(regex, resource_name)
        if result is None:
            continue
        suffix = result.group(1)
        if keep(suffix):
            logging.info("Skipped [keep]: %s", resource_name)
            return
        if dry_run:
            logging.info(
                "----- [Dry Run] Matched resource %s (prefix=%s, suffix=%s)",
                resource_name,
                resource_prefix,
                suffix,
            )
        try:
            remove_fn(
                project=project,
                prefix=resource_prefix,
                health_check_url=resource.get("selfLink"),
                suffix=suffix,
                network=network,
                enable_dualstack=enable_dualstack,
                compute_api_version=compute_api_version,
                dry_run=dry_run,
            )
        except Exception as err:  # noqa pylint: disable=broad-except
            _CLEANUP_RESULT.add_error(
                f"Error while processing TD resource {resource_name}: {err}"
            )
            logging.exception(
                "----- Skipped [cleanup error]: %s", resource_name
            )
        return
    logging.info("----- Skipped [does not matching resource name templates]")


def delete_leaked_td_resources(
    dry_run,
    td_resource_rules,
    project,
    network,
    resources,
    enable_dualstack: bool = False,
    compute_api_version: str = "v1",
):
    for resource in resources:
        _delete_leaked_td_resource(
            dry_run=dry_run,
            td_resource_rules=td_resource_rules,
            project=project,
            network=network,
            resource=resource,
            enable_dualstack=enable_dualstack,
            compute_api_version=compute_api_version,
        )


def delete_k8s_resources(
    dry_run,
    k8s_resource_rules,
    project,
    network,
    k8s_api_manager,
    gcp_service_account,
    namespaces,
    enable_dualstack: bool = False,
):
    gcp_api_manager = gcp.api.GcpApiManager()
    for ns in namespaces:
        namespace_name: str = ns.metadata.name
        if namespace_name in K8S_PROTECTED_NAMESPACES:
            continue

        logger.info("-----")
        logger.info("----- Cleaning up k8s namespaces %s", namespace_name)

        if ns.metadata.creation_timestamp > get_expire_timestamp():
            logging.info(
                "----- Skipped [resource is within expiry date]: %s",
                namespace_name,
            )
            continue

        if dry_run:
            # Skip deletion for dry-runs
            logging.info("----- Skipped [Dry Run]: %s", ns.metadata.name)
            continue

        rule: K8sResourceRule = _rule_match_k8s_namespace(
            namespace_name, k8s_resource_rules
        )
        if not rule:
            logging.info(
                "----- Skipped [does not matching resource name templates]: %s",
                namespace_name,
            )
            continue

        # Cleaning up.
        try:
            rule.cleanup_ns_fn(
                project,
                network,
                k8s_api_manager,
                namespace_name,
                gcp_api_manager,
                gcp_service_account,
                suffix=("alt" if SECONDARY.value else None),
                enable_dualstack=enable_dualstack,
            )
        except k8s.NotFound:
            logging.warning("----- Skipped [not found]: %s", namespace_name)
        except retryers.RetryError as err:
            _CLEANUP_RESULT.add_error(
                "Retries exhausted while waiting for the "
                f"deletion of namespace {namespace_name}: "
                f"{err}"
            )
            logging.exception(
                "----- Skipped [cleanup timed out]: %s", namespace_name
            )
        except Exception as err:  # noqa pylint: disable=broad-except
            _CLEANUP_RESULT.add_error(
                "Unexpected error while deleting "
                f"namespace {namespace_name}: {err}"
            )
            logging.exception(
                "----- Skipped [cleanup unexpected error]: %s", namespace_name
            )

    logger.info("-----")


def _rule_match_k8s_namespace(
    namespace_name: str, k8s_resource_rules: List[K8sResourceRule]
) -> Optional[K8sResourceRule]:
    for rule in k8s_resource_rules:
        result = re.search(rule.expression, namespace_name)
        if result is not None:
            return rule
    return None


def find_and_remove_leaked_k8s_resources(
    dry_run,
    project,
    network,
    gcp_service_account,
    k8s_context,
    enable_dualstack: bool = False,
):
    k8s_resource_rules: List[K8sResourceRule] = []
    for prefix in CLIENT_PREFIXES.value:
        k8s_resource_rules.append(
            K8sResourceRule(f"{prefix}-client-(.*)", cleanup_client)
        )
    for prefix in SERVER_PREFIXES.value:
        if prefix == GAMMA_PREFIX:
            k8s_resource_rules.append(
                K8sResourceRule(f"{prefix}-server-(.*)", cleanup_gamma_server)
            )
        else:
            k8s_resource_rules.append(
                K8sResourceRule(f"{prefix}-server-(.*)", cleanup_server)
            )

    # Delete leaked k8s namespaces, those usually mean there are leaked testing
    # client/servers from the gke framework.
    k8s_api_manager = k8s.KubernetesApiManager(k8s_context)
    nss = k8s_api_manager.core.list_namespace()
    delete_k8s_resources(
        dry_run,
        k8s_resource_rules,
        project,
        network,
        k8s_api_manager,
        gcp_service_account,
        nss.items,
        enable_dualstack,
    )


def find_and_remove_leaked_td_resources(
    dry_run,
    project,
    network,
    enable_dualstack: bool = False,
    compute_api_version: str = "v1",
):
    cleanup_legacy: bool = MODE.value != "td_no_legacy"
    td_resource_rules = [
        # itmes in each tuple, in order
        # - regex to match
        # - prefix of the resource (only used by gke resources)
        # - function to check of the resource should be kept
        # - function to delete the resource
    ]

    if cleanup_legacy:
        td_resource_rules += [
            (
                r"test-hc(.*)",
                "",
                is_marked_as_keep_gce,
                cleanup_legacy_driver_resources,
            ),
            (
                r"test-template(.*)",
                "",
                is_marked_as_keep_gce,
                cleanup_legacy_driver_resources,
            ),
        ]

    # Instance templates are not evidence for cleaning up a TD backend.
    legacy_resource_rules = td_resource_rules.copy()
    for prefix in TD_RESOURCE_PREFIXES.value:
        td_resource_rules.append(
            (
                rf"^{re.escape(prefix)}-health-check-(.+)$",
                prefix,
                is_marked_as_keep_gke,
                cleanup_td_for_gke,
            ),
        )

    # List resources older than KEEP_PERIOD. We only list health-checks and
    # instance templates because these are leaves in the resource dependency
    # tree.
    #
    # E.g. forwarding-rule depends on the target-proxy. So leaked
    # forwarding-rule indicates there's a leaked target-proxy (because this
    # target proxy cannot deleted unless the forwarding rule is deleted). The
    # leaked target-proxy is guaranteed to be a super set of leaked
    # forwarding-rule.
    compute = gcp.compute.ComputeV1(
        gcp.api.GcpApiManager(), project, version=compute_api_version
    )
    leaked_health_checks = []
    for item in compute.list_health_check().get("items", []):
        if (
            dateutil.parser.isoparse(item["creationTimestamp"])
            <= get_expire_timestamp()
        ):
            leaked_health_checks.append(item)

    delete_leaked_td_resources(
        dry_run,
        td_resource_rules,
        project,
        network,
        leaked_health_checks,
        enable_dualstack,
        compute_api_version,
    )

    # Delete leaked instance templates, those usually mean there are leaked VMs
    # from the gce framework. Also note that this is only needed for the gce
    # resources.
    if cleanup_legacy:
        leaked_instance_templates = exec_gcloud(
            project, "compute", "instance-templates", "list"
        )
        if leaked_instance_templates is None:
            # exec_gcloud logs the failure and returns None.
            _CLEANUP_RESULT.add_error("Failed to list instance templates")
        elif leaked_instance_templates:
            delete_leaked_td_resources(
                dry_run,
                legacy_resource_rules,
                project,
                network,
                leaked_instance_templates,
            )


def main(argv):
    # TODO(sergiitk): instead, base on absltest so that result.xml is available.
    if len(argv) > 1:
        raise app.UsageError("Too many command-line arguments.")
    load_keep_config()

    # Must be called before KubernetesApiManager or GcpApiManager init.
    xds_flags.set_socket_default_timeout_from_flag()

    project: str = xds_flags.PROJECT.value
    network: str = xds_flags.NETWORK.value
    gcp_service_account: str = xds_k8s_flags.GCP_SERVICE_ACCOUNT.value
    dry_run: bool = DRY_RUN.value
    k8s_context: str = xds_k8s_flags.KUBE_CONTEXT.value
    enable_dualstack: bool = xds_flags.ENABLE_DUALSTACK.value
    compute_api_version: str = xds_flags.COMPUTE_API_VERSION.value

    if MODE.value in ("td", "td_no_legacy"):
        find_and_remove_leaked_td_resources(
            dry_run, project, network, enable_dualstack, compute_api_version
        )
    elif MODE.value == "k8s":
        # 'unset' value is used in td-only mode to bypass the validation
        # for the required  flag.
        assert k8s_context != "unset"
        find_and_remove_leaked_k8s_resources(
            dry_run,
            project,
            network,
            gcp_service_account,
            k8s_context,
            enable_dualstack,
        )

    logger.info("##################### Done cleaning up #####################")
    if _CLEANUP_RESULT.error_count > 0:
        logger.error(
            "Cleanup failed for %i resource(s). Errors: [\n%s\n].\n"
            "Please inspect the log files for stack traces corresponding "
            "to these errors.",
            _CLEANUP_RESULT.error_count,
            _CLEANUP_RESULT.format_messages(),
        )
        sys.exit(1)


if __name__ == "__main__":
    app.run(main)
