# Copyright 2020 gRPC authors.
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
# TODO(sergiitk): to k8s/ package, and get rid of k8s_internal, which is only
#   added to get around circular dependencies caused by k8s.py clashing with
#   k8s/__init__.py
import datetime
import enum
import functools
import json
import logging
import pathlib
import threading
from typing import Any, Callable, Final, List, Optional, Tuple, Union
import warnings

from kubernetes import client
from kubernetes import dynamic
from kubernetes import utils
import kubernetes.config
from kubernetes.dynamic import exceptions as dynamic_exc
from kubernetes.dynamic import resource as dynamic_res
from typing_extensions import Self, TypeAlias, override
import urllib3.exceptions
import yaml

import framework.errors
from framework.helpers import retryers
import framework.helpers.datetime
import framework.helpers.highlighter
from framework.infrastructure.k8s_internal import k8s_log_collector
from framework.infrastructure.k8s_internal import k8s_port_forwarder

logger = logging.getLogger(__name__)

# Type aliases
PodLogCollector = k8s_log_collector.PodLogCollector
PortForwarder = k8s_port_forwarder.PortForwarder
V1Deployment = client.V1Deployment
V1ServiceAccount = client.V1ServiceAccount
V1Pod = client.V1Pod
V1PodList = client.V1PodList
V1Service = client.V1Service
V1Namespace = client.V1Namespace
V1ObjectMeta = client.V1ObjectMeta

DynResourceInstance = dynamic_res.ResourceInstance
GammaMesh = DynResourceInstance
GammaGrpcRoute: TypeAlias = DynResourceInstance
GammaHttpRoute: TypeAlias = DynResourceInstance
GammaXRoute: TypeAlias = Union[GammaHttpRoute, GammaGrpcRoute]
GcpSessionAffinityPolicy = DynResourceInstance
GcpSessionAffinityFilter = DynResourceInstance
GcpBackendPolicy = DynResourceInstance
PodMonitoring = DynResourceInstance
_timedelta = datetime.timedelta
_datetime = datetime.datetime
_helper_datetime = framework.helpers.datetime
_HighlighterYaml = framework.helpers.highlighter.HighlighterYaml
_ApiException = client.ApiException
_FailToCreateError = utils.FailToCreateError

_RETRY_ON_EXCEPTIONS = (
    urllib3.exceptions.HTTPError,
    _ApiException,
    _FailToCreateError,
)


class RouteKind(enum.Enum):
    HTTP = "HTTPRoute"
    GRPC = "GRPCRoute"

    @classmethod
    def from_str(cls, name: str) -> Self:
        for kind in cls:
            if kind.value == name:
                return kind
        raise AttributeError(name)

    @override
    def __str__(self) -> str:
        return self.value


KIND_GAMMA_ROUTES: Final[tuple[str, ...]] = tuple(rk.value for rk in RouteKind)


def _server_restart_retryer() -> retryers.Retrying:
    return retryers.exponential_retryer_with_timeout(
        retry_on_exceptions=_RETRY_ON_EXCEPTIONS,
        wait_min=_timedelta(seconds=1),
        wait_max=_timedelta(seconds=10),
        timeout=_timedelta(minutes=3),
    )


def _too_many_requests_retryer() -> retryers.Retrying:
    return retryers.exponential_retryer_with_timeout(
        retry_on_exceptions=_RETRY_ON_EXCEPTIONS,
        wait_min=_timedelta(seconds=10),
        wait_max=_timedelta(seconds=30),
        timeout=_timedelta(minutes=3),
    )


def _quick_recovery_retryer() -> retryers.Retrying:
    return retryers.constant_retryer(
        wait_fixed=_timedelta(seconds=1),
        attempts=3,
        retry_on_exceptions=_RETRY_ON_EXCEPTIONS,
    )


def label_dict_to_selector(labels: dict) -> str:
    return ",".join(f"{k}=={v}" for k, v in labels.items())


class NotFound(Exception):
    """Indicates the resource is not found on the API server."""


class KubernetesApiManager:
    _client: client.ApiClient
    _dynamic_client: Optional[dynamic.DynamicClient] = None
    context: str
    apps: client.AppsV1Api
    core: client.CoreV1Api
    _apis: set[object]
    _dynamic_apis: set[str]

    def __init__(self, context: str):
        self.context = context
        self._client = self._new_client_from_context(context)
        self.apps = client.AppsV1Api(self.client)
        self.core = client.CoreV1Api(self.client)
        self._apis = {self.apps, self.core}
        self._dynamic_apis = set()
        self._dynamic_client = self._execute(self._new_dynamic_client)
        # TODO(https://github.com/kubernetes-client/python/issues/2101): remove
        #  when the issue is solved, and the kubernetes dependency is bumped.
        warnings.filterwarnings(
            "ignore",
            category=DeprecationWarning,
            module="kubernetes",
            message=(
                "HTTPResponse.getheaders?\\(\\) is deprecated"
                " and will be removed in urllib3 v2.1.0."
            ),
        )

    @property
    def client(self) -> client.ApiClient:
        return self._client

    @property
    def dynamic_client(self) -> dynamic.DynamicClient:
        return self._dynamic_client

    @functools.cache
    def grpc_route(self, version: str) -> dynamic_res.Resource:
        api_name = "gateway.networking.k8s.io"
        kind = "GRPCRoute"
        supported_versions = {
            "v1",
        }
        if version not in supported_versions:
            raise NotImplementedError(
                f"{kind} {api_name}/{version} not implemented."
            )

        return self._load_dynamic_api(api_name, version, kind)

    @functools.cache
    def http_route(self, version: str) -> dynamic_res.Resource:
        api_name = "gateway.networking.k8s.io"
        kind = "HTTPRoute"
        supported_versions = {"v1", "v1beta1"}
        if version not in supported_versions:
            raise NotImplementedError(
                f"{kind} {api_name}/{version} not implemented."
            )

        return self._load_dynamic_api(api_name, version, kind)

    @functools.cache
    def gcp_session_affinity_filter(self, version: str) -> dynamic_res.Resource:
        api_name = "networking.gke.io"
        kind = "GCPSessionAffinityFilter"
        supported_versions = ("v1",)
        if version not in supported_versions:
            raise NotImplementedError(
                f"{kind} {api_name}/{version} not implemented."
            )

        return self._load_dynamic_api(api_name, version, kind)

    @functools.cache
    def gcp_session_affinity_policy(self, version: str) -> dynamic_res.Resource:
        api_name = "networking.gke.io"
        kind = "GCPSessionAffinityPolicy"
        supported_versions = ("v1",)
        if version not in supported_versions:
            raise NotImplementedError(
                f"{kind} {api_name}/{version} not implemented."
            )

        return self._load_dynamic_api(api_name, version, kind)

    @functools.cache
    def gcp_backend_policy(self, version: str) -> dynamic_res.Resource:
        api_name = "networking.gke.io"
        kind = "GCPBackendPolicy"
        supported_versions = ("v1",)
        if version not in supported_versions:
            raise NotImplementedError(
                f"{kind} {api_name}/{version} not implemented."
            )

        return self._load_dynamic_api(api_name, version, kind)

    @functools.cache
    def pod_monitoring(self, version: str) -> dynamic_res.Resource:
        api_name = "monitoring.googleapis.com"
        kind = "PodMonitoring"
        supported_versions = ("v1",)
        if version not in supported_versions:
            raise NotImplementedError(
                f"{kind} {api_name}/{version} not implemented."
            )

        return self._load_dynamic_api(api_name, version, kind)

    def close(self):
        # TODO(sergiitk): [GAMMA] what to do with dynamic clients?
        self.client.close()

    def reload(self):
        self.close()
        self._client = self._new_client_from_context(self.context)
        # Update default configuration so that modules that initialize
        # ApiClient implicitly (e.g. kubernetes.watch.Watch) get the updates.
        client.Configuration.set_default(self._client.configuration)
        for api in self._apis:
            api.api_client = self._client
        if self._dynamic_client is not None:
            self._dynamic_client.client = self._client
            self._dynamic_client.configuration = self._client.configuration

    def _refresh_auth(self):
        logger.info("Reloading k8s api client to refresh the auth.")
        self.reload()

    def _new_dynamic_client(self) -> dynamic.DynamicClient:
        return dynamic.DynamicClient(self._client)

    @classmethod
    def _new_client_from_context(cls, context: str) -> "client.ApiClient":
        client_instance = kubernetes.config.new_client_from_config(
            context=context
        )
        logger.info(
            'Using kubernetes context "%s", active host: %s',
            context,
            client_instance.configuration.host,
        )
        # TODO(sergiitk): fine-tune if we see the total wait unreasonably long.
        client_instance.configuration.retries = 10
        return client_instance

    def _load_dynamic_api(
        self, api_name: str, version: str, kind: str
    ) -> dynamic_res.Resource:
        api_version = f"{api_name}/{version}"
        try:
            k8s_api: dynamic_res.Resource = self._execute(
                self.dynamic_client.resources.get,
                api_version=api_version,
                kind=kind,
            )
            self._dynamic_apis.add(k8s_api.group_version)
            return k8s_api
        except dynamic_exc.ResourceNotFoundError as err:
            raise RuntimeError(
                f"Couldn't discover k8s API {api_version}, resource {kind}",
            ) from err

    def _execute(self, method: Callable[[Any], object], *args, **kwargs):
        # Note: Intentionally leaving return type as unspecified to not confuse
        # pytype for methods that delegate calls to this wrapper.
        try:
            return method(*args, **kwargs)
        except _RETRY_ON_EXCEPTIONS as err:
            retryer = self._handle_exception(err)
            if retryer is not None:
                # Wrap the method to handle 404 error translation neatly.
                def method_with_404_handler(*w_args, **w_kwargs):
                    try:
                        return method(*w_args, **w_kwargs)
                    except _ApiException as e:
                        if e.status == 404:
                            # This will raise NotFound and stop retries
                            self._handle_api_exception(e)
                        raise

                return retryer(method_with_404_handler, *args, **kwargs)
            raise

    def _handle_exception(self, err: Exception) -> Optional[retryers.Retrying]:
        # TODO(sergiitk): replace returns with match/case when we use to py3.10.
        # pylint: disable=too-many-return-statements

        # Unwrap MaxRetryError.
        if isinstance(err, urllib3.exceptions.MaxRetryError):
            return self._handle_exception(err.reason) if err.reason else None

        # We consider all `NewConnectionError`s as caused by a k8s
        # API server restart. `NewConnectionError`s we've seen:
        #   - [Errno 110] Connection timed out
        #   - [Errno 111] Connection refused
        if isinstance(err, urllib3.exceptions.NewConnectionError):
            return _server_restart_retryer()

        # We consider all `ProtocolError`s with "Connection aborted" message
        # as caused by a k8s API server restart.
        # `ProtocolError`s we've seen:
        #   - RemoteDisconnected('Remote end closed connection
        #     without response')
        #   - ConnectionResetError(104, 'Connection reset by peer')
        if isinstance(err, urllib3.exceptions.ProtocolError):
            if "connection aborted" in str(err).lower():
                return _server_restart_retryer()
            else:
                # To cover other cases we didn't account for, and haven't
                # seen in the wild, f.e. "Connection broken"
                return _quick_recovery_retryer()

        # ApiException means the server has received our request and responded
        # with an error we can parse (except a few corner cases, f.e. SSLError).
        if isinstance(err, _ApiException):
            return self._handle_api_exception(err)

        # Unwrap FailToCreateError.
        if isinstance(err, _FailToCreateError):
            # We're always sending a single document, so we expect
            # a single wrapped exception in return.
            if len(err.api_exceptions) == 1:
                return self._handle_exception(err.api_exceptions[0])

        return None

    def _handle_api_exception(
        self, err: _ApiException
    ) -> Optional[retryers.Retrying]:
        # TODO(sergiitk): replace returns with match/case when we use to py3.10.
        # pylint: disable=too-many-return-statements

        # TODO(sergiitk): can I chain the retryers?
        logger.debug(
            "Handling k8s.ApiException: status=%s reason=%s body=%s headers=%s",
            err.status,
            err.reason,
            err.body,
            err.headers,
        )

        # TODO(sergiitk): [GAMMA] let dynamic/exception parse this instead?
        code: int = err.status
        body = err.body.lower() if err.body else ""
        if isinstance(body, bytes):
            body = body.decode("utf-8", "replace")

        # 401 Unauthorized: token might be expired, attempt auth refresh.
        if code == 401:
            self._refresh_auth()
            return _server_restart_retryer()

        # 404 Not Found. Make it easier for the caller to handle 404s.
        if code == 404:
            raise NotFound(
                "Kubernetes API returned 404 Not Found: "
                f"{self._status_message_or_body(body)}"
            ) from err

        # 409 Conflict
        # "Operation cannot be fulfilled on resourcequotas "foo": the object
        # has been modified; please apply your changes to the latest version
        # and try again".
        # See https://github.com/kubernetes/kubernetes/issues/67761
        if code == 409:
            return _quick_recovery_retryer()

        # 429 Too Many Requests: "Too many requests, please try again later"
        if code == 429:
            return _too_many_requests_retryer()

        # 500 Internal Server Error
        if code == 500:
            # Observed when using `kubectl proxy`.
            # "dial tcp 127.0.0.1:8080: connect: connection refused"
            if "connection refused" in body:
                return _server_restart_retryer()

            # Known 500 errors that should be treated as 429:
            # - Internal Server Error: "/api/v1/namespaces": the server has
            #   received too many requests and has asked us
            #   to try again later
            # - Internal Server Error: "/api/v1/namespaces/foo/services":
            #   the server is currently unable to handle the request
            if (
                "too many requests" in body
                or "currently unable to handle the request" in body
                or "enhance_your_calm" in body
            ):
                return _too_many_requests_retryer()

            # In other cases, just retry a few times in case the server
            # resumes normal operation.
            return _quick_recovery_retryer()

        # 504 Gateway Timeout:
        # "Timeout: request did not complete within the allotted timeout"
        if code == 504:
            return _server_restart_retryer()

        return None

    @classmethod
    def _status_message_or_body(cls, body: str) -> str:
        try:
            return str(json.loads(body)["message"])
        except (KeyError, ValueError):
            return body


class KubernetesNamespace:  # pylint: disable=too-many-public-methods
    _highlighter: framework.helpers.highlighter.Highlighter
    _api: KubernetesApiManager
    _name: str

    NEG_STATUS_ANNOTATION = "cloud.google.com/neg-status"
    MESH_ANNOTATION = "networking.gke.io/meshes"
    # TODO(sergiitk): get rid of _SEC variables, only use timedelta
    # timedelta.seconds: assumes none of the timeouts more than a day.
    DELETE_GRACE_PERIOD: Final[_timedelta] = _timedelta(seconds=5)
    DELETE_GRACE_PERIOD_SEC: Final[int] = DELETE_GRACE_PERIOD.seconds
    WAIT_SHORT_TIMEOUT: Final[_timedelta] = _timedelta(minutes=1)
    WAIT_SHORT_TIMEOUT_SEC: Final[int] = WAIT_SHORT_TIMEOUT.seconds
    WAIT_SHORT_SLEEP: Final[_timedelta] = _timedelta(seconds=1)
    WAIT_SHORT_SLEEP_SEC: Final[int] = WAIT_SHORT_SLEEP.seconds
    # TODO(sergiitk): timedelta form for the rest
    WAIT_MEDIUM_TIMEOUT_SEC: int = 5 * 60
    WAIT_MEDIUM_SLEEP_SEC: int = 10
    WAIT_LONG_TIMEOUT_SEC: int = 10 * 60
    WAIT_LONG_SLEEP_SEC: int = 30
    WAIT_POD_START_TIMEOUT_SEC: int = 3 * 60

    # TODO(sergiitk): Find a better way. Maybe like in framework.rpc.grpc?
    wait_for_namespace_deleted_timeout_sec = None
    wait_for_namespace_deleted_sleep_sec = None

    def __init__(self, api: KubernetesApiManager, name: str):
        self._api = api
        self._name = name
        self._highlighter = _HighlighterYaml()

    @property
    def name(self):
        return self._name

    @property
    @functools.cache
    def api_gke_mesh(self) -> dynamic_res.Resource:
        return self._get_dynamic_api("net.gke.io/v1alpha1", "TDMesh")

    @property
    @functools.cache
    def api_grpc_route(self) -> dynamic_res.Resource:
        return self._get_dynamic_api(
            "gateway.networking.k8s.io/v1",
            "GRPCRoute",
        )

    @property
    @functools.cache
    def api_http_route(self) -> dynamic_res.Resource:
        return self._get_dynamic_api(
            "gateway.networking.k8s.io/v1beta1",
            "HTTPRoute",
        )

    @property
    def gamma_route_apis(self):
        return {
            RouteKind.HTTP: self.api_http_route,
            RouteKind.GRPC: self.api_grpc_route,
        }

    @property
    @functools.cache
    def api_session_affinity_filter(self) -> dynamic_res.Resource:
        return self._get_dynamic_api(
            "networking.gke.io/v1",
            "GCPSessionAffinityFilter",
        )

    @property
    @functools.cache
    def api_session_affinity_policy(self) -> dynamic_res.Resource:
        return self._get_dynamic_api(
            "networking.gke.io/v1",
            "GCPSessionAffinityPolicy",
        )

    @property
    @functools.cache
    def pod_monitoring(self) -> dynamic_res.Resource:
        return self._get_dynamic_api(
            "monitoring.googleapis.com/v1",
            "PodMonitoring",
        )

    @property
    @functools.cache
    def api_backend_policy(self) -> dynamic_res.Resource:
        return self._get_dynamic_api(
            "networking.gke.io/v1",
            "GCPBackendPolicy",
        )

    def _refresh_auth(self):
        self._api._refresh_auth()

    def _apply_manifest_single(self, manifest) -> object:
        k8s_objects = utils.create_from_dict(
            self._api.client, manifest, namespace=self.name
        )
        if len(k8s_objects) != 1:
            raise ValueError(
                f"Expected exactly one k8s object created from"
                f" manifest {manifest}"
            )
        return k8s_objects[0]

    def _apply_manifest_custom_object(self, manifest) -> DynResourceInstance:
        api = self._get_dynamic_api(manifest["apiVersion"], manifest["kind"])
        return api.create(manifest)

    @functools.cache
    def _get_dynamic_api(self, api_version, kind) -> dynamic_res.Resource:
        group, _, version = api_version.partition("/")

        # TODO(sergiitk): [GAMMA] Needs to be improved. This all is very clunky
        #  when considered together with _get_dynamic_api and api_gke_mesh,
        #  api_grpc_route.
        if group == "networking.gke.io":
            if kind == "GCPSessionAffinityFilter":
                return self._api.gcp_session_affinity_filter(version)
            elif kind == "GCPSessionAffinityPolicy":
                return self._api.gcp_session_affinity_policy(version)
            elif kind == "GCPBackendPolicy":
                return self._api.gcp_backend_policy(version)
        elif group == "gateway.networking.k8s.io":
            if kind == "GRPCRoute":
                return self._api.grpc_route(version)
            elif kind == "HTTPRoute":
                return self._api.http_route(version)
        elif group == "monitoring.googleapis.com":
            if kind == "PodMonitoring":
                return self._api.pod_monitoring(version)

        raise NotImplementedError(
            f"{kind} ({group}) {api_version} not implemented."
        )

    def _get_resource(self, method: Callable[[Any], object], *args, **kwargs):
        try:
            return self._execute(method, *args, **kwargs)
        except NotFound:
            # Instead of throwing an error when a resource doesn't exist,
            # just return None.
            return None

    def _get_dyn_resource(
        self, api: dynamic_res.Resource, name, *args, **kwargs
    ) -> Optional[DynResourceInstance]:
        try:
            return self._execute(
                api.get, name=name, namespace=self.name, *args, **kwargs
            )
        except (NotFound, dynamic_exc.NotFoundError):
            # Instead of throwing an error when a resource doesn't exist,
            # just return None.
            return None

    def _execute(self, method: Callable[[Any], object], *args, **kwargs):
        return self._api._execute(method, *args, **kwargs)

    def create_single_resource(self, manifest, custom_object: bool = False):
        if custom_object:
            return self._execute(self._apply_manifest_custom_object, manifest)

        return self._execute(self._apply_manifest_single, manifest)

    def get_service(self, name) -> V1Service:
        return self._get_resource(
            self._api.core.read_namespaced_service, name, self.name
        )

    def get_gamma_mesh(self, name) -> Optional[GammaMesh]:
        return self._get_dyn_resource(self.api_gke_mesh, name)

    def get_gamma_route(
        self, name: str, *, kind: RouteKind
    ) -> Optional[GammaXRoute]:
        return self._get_dyn_resource(self.gamma_route_apis[kind], name)

    def get_session_affinity_policy(
        self, name
    ) -> Optional[GcpSessionAffinityPolicy]:
        return self._get_dyn_resource(self.api_session_affinity_policy, name)

    def get_session_affinity_filter(
        self, name
    ) -> Optional[GcpSessionAffinityFilter]:
        return self._get_dyn_resource(self.api_session_affinity_filter, name)

    def get_backend_policy(self, name) -> Optional[GcpBackendPolicy]:
        return self._get_dyn_resource(self.api_backend_policy, name)

    def get_service_account(self, name) -> V1Service:
        return self._get_resource(
            self._api.core.read_namespaced_service_account, name, self.name
        )

    def delete_service(
        self, name, grace_period_seconds=DELETE_GRACE_PERIOD_SEC
    ):
        self._execute(
            self._api.core.delete_namespaced_service,
            name=name,
            namespace=self.name,
            body=client.V1DeleteOptions(
                propagation_policy="Foreground",
                grace_period_seconds=grace_period_seconds,
            ),
        )

    def delete_service_account(
        self, name, grace_period_seconds=DELETE_GRACE_PERIOD_SEC
    ):
        self._execute(
            self._api.core.delete_namespaced_service_account,
            name=name,
            namespace=self.name,
            body=client.V1DeleteOptions(
                propagation_policy="Foreground",
                grace_period_seconds=grace_period_seconds,
            ),
        )

    def delete_gamma_mesh(
        self,
        name: str,
        grace_period_seconds=DELETE_GRACE_PERIOD_SEC,
    ) -> None:
        # TODO(sergiitk): [GAMMA] Can we call delete on dynamic_res.ResourceList
        #  to avoid no-member issues due to dynamic_res.Resource proxying calls?
        self._execute(
            self.api_gke_mesh.delete,  # pylint: disable=no-member
            name=name,
            namespace=self.name,
            propagation_policy="Foreground",
            grace_period_seconds=grace_period_seconds,
        )

    def delete_gamma_route(
        self,
        name: str,
        *,
        kind: RouteKind,
        grace_period_seconds: int = DELETE_GRACE_PERIOD_SEC,
    ) -> None:
        # TODO(sergiitk): [GAMMA] Can we call delete on dynamic_res.ResourceList
        #  to avoid no-member issues due to dynamic_res.Resource proxying calls?
        self._execute(
            self.gamma_route_apis[kind].delete,  # pylint: enable=no-member
            name=name,
            namespace=self.name,
            propagation_policy="Foreground",
            grace_period_seconds=grace_period_seconds,
        )

    def delete_session_affinity_policy(
        self,
        name: str,
        grace_period_seconds=DELETE_GRACE_PERIOD_SEC,
    ) -> None:
        self._execute(
            self.api_session_affinity_policy.delete,  # pylint: disable=no-member
            name=name,
            namespace=self.name,
            propagation_policy="Foreground",
            grace_period_seconds=grace_period_seconds,
        )

    def delete_session_affinity_filter(
        self,
        name: str,
        grace_period_seconds=DELETE_GRACE_PERIOD_SEC,
    ) -> None:
        self._execute(
            self.api_session_affinity_filter.delete,  # pylint: disable=no-member
            name=name,
            namespace=self.name,
            propagation_policy="Foreground",
            grace_period_seconds=grace_period_seconds,
        )

    def delete_pod_monitoring(
        self,
        name: str,
        grace_period_seconds=DELETE_GRACE_PERIOD_SEC,
    ) -> None:
        self._execute(
            self.pod_monitoring.delete,  # pylint: disable=no-member
            name=name,
            namespace=self.name,
            propagation_policy="Foreground",
            grace_period_seconds=grace_period_seconds,
        )

    def delete_backend_policy(
        self,
        name: str,
        grace_period_seconds=DELETE_GRACE_PERIOD_SEC,
    ) -> None:
        self._execute(
            self.api_backend_policy.delete,  # pylint: disable=no-member
            name=name,
            namespace=self.name,
            propagation_policy="Foreground",
            grace_period_seconds=grace_period_seconds,
        )

    def delete_pod(
        self,
        name: str,
        *,
        grace_period: Optional[_timedelta] = DELETE_GRACE_PERIOD,
    ) -> None:
        delete_options = client.V1DeleteOptions(propagation_policy="Foreground")

        # Checking for None because 0 is valid grace period value, meaning
        # immediate deletion. While not setting the field indicates the
        # grace period defaults to k8s's setting (usually 30s).
        if grace_period is not None:
            delete_options.grace_period_seconds = int(
                grace_period.total_seconds()
            )

        self._execute(
            self._api.core.delete_namespaced_pod,
            name=name,
            namespace=self.name,
            body=delete_options,
        )

    def wait_for_pod_deleted(
        self,
        name: str,
        timeout: _timedelta = WAIT_SHORT_TIMEOUT,
        retry_wait: _timedelta = WAIT_SHORT_SLEEP,
    ) -> None:
        retryer = retryers.constant_retryer(
            wait_fixed=retry_wait,
            timeout=timeout,
            check_result=lambda pod: pod is None,
        )
        retryer(self.get_pod, name)

    def get(self) -> V1Namespace:
        return self._get_resource(self._api.core.read_namespace, self.name)

    def delete(self, grace_period_seconds=DELETE_GRACE_PERIOD_SEC):
        self._execute(
            self._api.core.delete_namespace,
            name=self.name,
            body=client.V1DeleteOptions(
                propagation_policy="Foreground",
                grace_period_seconds=grace_period_seconds,
            ),
        )

    def wait_for_service_deleted(
        self,
        name: str,
        timeout_sec: int = WAIT_SHORT_TIMEOUT_SEC,
        wait_sec: int = WAIT_SHORT_SLEEP_SEC,
    ) -> None:
        retryer = retryers.constant_retryer(
            wait_fixed=_timedelta(seconds=wait_sec),
            timeout=_timedelta(seconds=timeout_sec),
            check_result=lambda service: service is None,
        )
        retryer(self.get_service, name)

    def wait_for_get_gamma_mesh_deleted(
        self,
        name: str,
        timeout_sec: int = WAIT_MEDIUM_TIMEOUT_SEC,
        wait_sec: int = WAIT_MEDIUM_SLEEP_SEC,
    ) -> None:
        retryer = retryers.constant_retryer(
            wait_fixed=_timedelta(seconds=wait_sec),
            timeout=_timedelta(seconds=timeout_sec),
            check_result=lambda mesh: mesh is None,
        )
        retryer(self.get_gamma_mesh, name)

    def wait_for_get_gamma_route_deleted(
        self,
        name: str,
        kind: RouteKind,
        timeout_sec: int = WAIT_SHORT_TIMEOUT_SEC,
        wait_sec: int = WAIT_SHORT_SLEEP_SEC,
    ) -> None:
        retryer = retryers.constant_retryer(
            wait_fixed=_timedelta(seconds=wait_sec),
            timeout=_timedelta(seconds=timeout_sec),
            check_result=lambda route: route is None,
        )
        retryer(self.get_gamma_route, name, kind=kind)

    def wait_for_mesh_annotation_on_gamma_route(
        self,
        name: str,
        kind: RouteKind,
        timeout_sec: int = WAIT_SHORT_TIMEOUT_SEC,
        wait_sec: int = WAIT_SHORT_SLEEP_SEC,
    ) -> None:
        logger.info(
            """Waiting for '%s' annotation to be assigned to gamma route %s of kind %s in namespace
             %s""",
            self.MESH_ANNOTATION,
            name,
            kind,
            self.name,
        )
        timeout = _timedelta(seconds=timeout_sec)
        retryer = retryers.constant_retryer(
            wait_fixed=_timedelta(seconds=wait_sec),
            timeout=timeout,
            check_result=self._has_mesh_annotation,
        )
        try:
            retryer(self.get_gamma_route, name, kind=kind)
        except retryers.RetryError as retry_err:
            route = retry_err.result()
            fetch_error = ""
            if route is None:
                try:
                    route = self.get_gamma_route(name, kind=kind)
                except Exception as err:  # pylint: disable=broad-except
                    logger.warning(
                        "Failed to fetch %s %s/%s for diagnostics: %s",
                        kind,
                        self.name,
                        name,
                        err,
                    )
                    fetch_error = f"Failed to fetch route: {err}"
            route_status = fetch_error or self._format_gamma_route_status(route)
            route_events = self._format_gamma_route_events(name, kind)
            logger.warning(
                "Timed out waiting for '%s' on %s %s/%s.\n"
                "Route status:\n%s\nRecent events:\n%s",
                self.MESH_ANNOTATION,
                kind,
                self.name,
                name,
                route_status,
                route_events,
            )
            note = framework.errors.FrameworkError.note_blanket_error_info_below(
                "The Gamma route wasn't attached a mesh annotation.",
                info_below=(
                    f"Timeout {timeout} (h:mm:ss) waiting for {kind} {name} in"
                    f" namespace {self.name} to report the"
                    f" '{self.MESH_ANNOTATION}' metadata annotation."
                    f"\nThis indicates GKE Gateway Controller has not finished"
                    f" reconciling the route to Cloud Service Mesh (or failed"
                    f" during sync)."
                    f"\nRoute status:\n{route_status}"
                    f"\nRecent events:\n{route_events}"
                ),
            )
            retry_err.add_note(note)
            raise

    @classmethod
    def _has_mesh_annotation(cls, resource: Optional[GammaXRoute]) -> bool:
        if resource is None or resource.metadata is None:
            return False
        annotations = resource.metadata.annotations
        if annotations is None:
            return False
        # Dynamic ResourceField.__iter__ yields (key, value) tuples instead of
        # keys, so `key in ResourceField` always evaluates to False.
        if hasattr(annotations, "to_dict"):
            annotations = annotations.to_dict()
        return isinstance(annotations, dict) and bool(
            annotations.get(cls.MESH_ANNOTATION)
        )

    def _format_gamma_route_status(self, route: Optional[GammaXRoute]) -> str:
        if route is None:
            return "Route not found"
        try:
            status = getattr(route, "status", None)
            if status is None:
                return "No status reported"
            status_dict = (
                status.to_dict() if hasattr(status, "to_dict") else status
            )
            if isinstance(status_dict, dict):
                if not status_dict:
                    return "No status reported"
                return self._pretty_format(status_dict, highlight=False).strip()
            return str(status_dict)
        except Exception as err:  # pylint: disable=broad-except
            return f"Failed to format route status: {err}"

    def _format_gamma_route_events(
        self, name: str, kind: RouteKind, *, limit: int = 20
    ) -> str:
        try:
            events_list = self._execute(
                self._api.core.list_namespaced_event,
                self.name,
                field_selector=(
                    f"involvedObject.name={name},"
                    f"involvedObject.kind={kind.value}"
                ),
            )
            items = list(getattr(events_list, "items", None) or [])
            if not items:
                return "No events found"

            items.sort(key=self._event_timestamp)
            return "\n".join(
                self._format_event(event) for event in items[-limit:]
            )
        except Exception as err:  # pylint: disable=broad-except
            return f"Failed to fetch or format events: {err}"

    @staticmethod
    def _event_timestamp(event: Any) -> str:
        ts = (
            getattr(event, "last_timestamp", None)
            or getattr(event, "event_time", None)
            or getattr(event, "first_timestamp", None)
            or getattr(
                getattr(event, "metadata", None),
                "creation_timestamp",
                None,
            )
        )
        return ts.isoformat() if hasattr(ts, "isoformat") else str(ts or "")

    @classmethod
    def _format_event(cls, event: Any) -> str:
        ts = cls._event_timestamp(event) or "unknown-time"
        event_type = getattr(event, "type", None) or "Unknown"
        reason = getattr(event, "reason", None) or "Unknown"
        count = getattr(event, "count", None)
        count_str = f" (x{count})" if count and count > 1 else ""
        message = getattr(event, "message", None) or ""
        return f"[{ts}] {event_type} {reason}{count_str}: {message}"

    def wait_for_get_session_affinity_policy_deleted(
        self,
        name: str,
        timeout_sec: int = WAIT_MEDIUM_TIMEOUT_SEC,
        wait_sec: int = WAIT_MEDIUM_SLEEP_SEC,
    ) -> None:
        retryer = retryers.constant_retryer(
            wait_fixed=_timedelta(seconds=wait_sec),
            timeout=_timedelta(seconds=timeout_sec),
            check_result=lambda affinity_policy: affinity_policy is None,
        )
        retryer(self.get_session_affinity_policy, name)

    def wait_for_get_session_affinity_filter_deleted(
        self,
        name: str,
        timeout_sec: int = WAIT_MEDIUM_TIMEOUT_SEC,
        wait_sec: int = WAIT_MEDIUM_SLEEP_SEC,
    ) -> None:
        retryer = retryers.constant_retryer(
            wait_fixed=_timedelta(seconds=wait_sec),
            timeout=_timedelta(seconds=timeout_sec),
            check_result=lambda affinity_filter: affinity_filter is None,
        )
        retryer(self.get_session_affinity_filter, name)

    def wait_for_get_backend_policy_deleted(
        self,
        name: str,
        timeout_sec: int = WAIT_MEDIUM_TIMEOUT_SEC,
        wait_sec: int = WAIT_MEDIUM_SLEEP_SEC,
    ) -> None:
        retryer = retryers.constant_retryer(
            wait_fixed=_timedelta(seconds=wait_sec),
            timeout=_timedelta(seconds=timeout_sec),
            check_result=lambda backend_policy: backend_policy is None,
        )
        retryer(self.get_backend_policy, name)

    def wait_for_service_account_deleted(
        self,
        name: str,
        timeout_sec: int = WAIT_SHORT_TIMEOUT_SEC,
        wait_sec: int = WAIT_SHORT_SLEEP_SEC,
    ) -> None:
        retryer = retryers.constant_retryer(
            wait_fixed=_timedelta(seconds=wait_sec),
            timeout=_timedelta(seconds=timeout_sec),
            check_result=lambda service_account: service_account is None,
        )
        retryer(self.get_service_account, name)

    def wait_for_namespace_deleted(
        self,
        timeout_sec: Optional[int] = None,
        wait_sec: Optional[int] = None,
    ) -> None:
        if timeout_sec is None:
            if self.wait_for_namespace_deleted_timeout_sec is not None:
                timeout_sec = self.wait_for_namespace_deleted_timeout_sec
            else:
                timeout_sec = self.WAIT_LONG_TIMEOUT_SEC
        if wait_sec is None:
            if self.wait_for_namespace_deleted_sleep_sec is not None:
                wait_sec = self.wait_for_namespace_deleted_timeout_sec
            else:
                wait_sec = self.WAIT_LONG_SLEEP_SEC

        retryer = retryers.constant_retryer(
            wait_fixed=_timedelta(seconds=wait_sec),
            timeout=_timedelta(seconds=timeout_sec),
            check_result=lambda namespace: namespace is None,
        )
        retryer(self.get)

    def wait_for_service_neg_status_annotation(
        self,
        name: str,
        timeout_sec: int = WAIT_SHORT_TIMEOUT_SEC,
        wait_sec: int = WAIT_SHORT_SLEEP_SEC,
    ) -> None:
        timeout = _timedelta(seconds=timeout_sec)
        retryer = retryers.constant_retryer(
            wait_fixed=_timedelta(seconds=wait_sec),
            timeout=timeout,
            check_result=self._check_service_neg_status_annotation,
        )
        try:
            retryer(self.get_service, name)
        except retryers.RetryError as retry_err:
            result = retry_err.result()
            note = framework.errors.FrameworkError.note_blanket_error_info_below(
                "A Kubernetes Service wasn't assigned a NEG (Network Endpoint"
                " Group) status annotation.",
                info_below=(
                    f"Timeout {timeout} (h:mm:ss) waiting for Kubernetes"
                    f" Service {name} in the namespace {self.name} to report"
                    f" the '{self.NEG_STATUS_ANNOTATION}' metadata annotation."
                    f"\nThis indicates the NEG wasn't created OR"
                    f" the NEG creation event hasn't propagated to Kubernetes."
                    f" Service metadata:\n"
                    f"{self.pretty_format_metadata(result, highlight=False)}"
                    f"Service status:\n"
                    f"{self.pretty_format_status(result, highlight=False)}"
                ),
            )
            retry_err.add_note(note)
            raise

    def parse_service_neg_status(
        self, service_name: str, service_port: int
    ) -> Tuple[str, List[str]]:
        service = self.get_service(service_name)
        neg_info: dict = json.loads(
            service.metadata.annotations[self.NEG_STATUS_ANNOTATION]
        )
        neg_name: str = neg_info["network_endpoint_groups"][str(service_port)]
        neg_zones: List[str] = neg_info["zones"]
        return neg_name, neg_zones

    def get_deployment(self, name) -> V1Deployment:
        return self._get_resource(
            self._api.apps.read_namespaced_deployment, name, self.name
        )

    def delete_deployment(
        self, name: str, grace_period_seconds: int = DELETE_GRACE_PERIOD_SEC
    ) -> None:
        self._execute(
            self._api.apps.delete_namespaced_deployment,
            name=name,
            namespace=self.name,
            body=client.V1DeleteOptions(
                propagation_policy="Foreground",
                grace_period_seconds=grace_period_seconds,
            ),
        )

    def list_deployment_pods(self, deployment: V1Deployment) -> List[V1Pod]:
        # V1LabelSelector.match_expressions not supported at the moment
        return self.list_pods_with_labels(deployment.spec.selector.match_labels)

    def wait_for_deployment_available_replicas(
        self,
        name: str,
        count: int = 1,
        timeout_sec: int = WAIT_MEDIUM_TIMEOUT_SEC,
        wait_sec: int = WAIT_SHORT_SLEEP_SEC,
    ) -> V1Deployment:
        timeout = _timedelta(seconds=timeout_sec)
        retryer = retryers.constant_retryer(
            wait_fixed=_timedelta(seconds=wait_sec),
            timeout=timeout,
            check_result=lambda depl: self._replicas_available(depl, count),
        )
        try:
            return retryer(self.get_deployment, name)
        except retryers.RetryError as retry_err:
            result = retry_err.result()
            note = framework.errors.FrameworkError.note_blanket_error_info_below(
                "The deployment didn't report one or several pods available"
                " (ready for at least minReadySeconds).",
                info_below=(
                    f"Timeout {timeout} (h:mm:ss) waiting for deployment {name}"
                    f" to report {count} replicas available. Last status:\n"
                    f"{self.pretty_format_status(result, highlight=False)}"
                ),
            )
            retry_err.add_note(note)
            raise

    def wait_for_deployment_replica_count(
        self,
        deployment: V1Deployment,
        count: int = 1,
        *,
        timeout_sec: int = WAIT_MEDIUM_TIMEOUT_SEC,
        wait_sec: int = WAIT_SHORT_SLEEP_SEC,
    ) -> None:
        timeout = _timedelta(seconds=timeout_sec)
        retryer = retryers.constant_retryer(
            wait_fixed=_timedelta(seconds=wait_sec),
            timeout=timeout,
            check_result=lambda pods: len(pods) == count,
        )
        try:
            retryer(self.list_deployment_pods, deployment)
        except retryers.RetryError as retry_err:
            result = retry_err.result(default=[])
            note = framework.errors.FrameworkError.note_blanket_error_info_below(
                "The deployment was unable to initialize one or several pods.",
                info_below=(
                    f"Timeout {timeout} (h:mm:ss) waiting for pod count"
                    f" {count}, got: {len(result)}. Pod statuses:\n"
                    f"{self.pretty_format_status(result, highlight=False)}"
                ),
            )
            retry_err.add_note(note)
            raise

    def wait_for_deployment_deleted(
        self,
        deployment_name: str,
        timeout_sec: int = WAIT_MEDIUM_TIMEOUT_SEC,
        wait_sec: int = WAIT_MEDIUM_SLEEP_SEC,
    ) -> None:
        retryer = retryers.constant_retryer(
            wait_fixed=_timedelta(seconds=wait_sec),
            timeout=_timedelta(seconds=timeout_sec),
            check_result=lambda deployment: deployment is None,
        )
        retryer(self.get_deployment, deployment_name)

    def list_pods_with_labels(self, labels: dict) -> List[V1Pod]:
        pod_list: V1PodList = self._execute(
            self._api.core.list_namespaced_pod,
            self.name,
            label_selector=label_dict_to_selector(labels),
        )
        return pod_list.items

    def get_pod(self, name: str) -> V1Pod:
        return self._get_resource(
            self._api.core.read_namespaced_pod, name, self.name
        )

    def wait_for_pod_started(
        self,
        pod_name: str,
        timeout_sec: int = WAIT_POD_START_TIMEOUT_SEC,
        wait_sec: int = WAIT_SHORT_SLEEP_SEC,
    ) -> None:
        timeout = _timedelta(seconds=timeout_sec)
        retryer = retryers.constant_retryer(
            wait_fixed=_timedelta(seconds=wait_sec),
            timeout=timeout,
            check_result=self._pod_started,
        )
        try:
            retryer(self.get_pod, pod_name)
        except retryers.RetryError as retry_err:
            result = retry_err.result()
            retry_err.add_note(
                framework.errors.FrameworkError.note_blanket_error_info_below(
                    "The pod didn't start within expected timeout.",
                    info_below=(
                        f"Timeout {timeout} (h:mm:ss) waiting for pod"
                        f" {pod_name} to start. Pod status:\n"
                        f"{self.pretty_format_status(result, highlight=False)}"
                    ),
                )
            )
            raise

    def port_forward_pod(
        self,
        pod: V1Pod,
        remote_port: int,
        local_port: Optional[int] = None,
        local_address: Optional[str] = None,
    ) -> k8s_port_forwarder.PortForwarder:
        destination = f"pod/{pod.metadata.name}"
        logger.info(
            "LOCAL DEV MODE: Enabling port forwarding to %s %s:%s",
            destination,
            pod.status.pod_ip,
            remote_port,
        )
        pf = k8s_port_forwarder.PortForwarder(
            context=self._api.context,
            namespace=self.name,
            destination=destination,
            remote_port=remote_port,
            local_port=local_port,
            local_address=local_address,
        )
        pf.connect()
        return pf

    def pod_start_logging(
        self,
        *,
        pod_name: str,
        log_path: pathlib.Path,
        log_stop_event: threading.Event,
        log_to_stdout: bool = False,
        log_timestamps: bool = False,
    ) -> PodLogCollector:
        pod_log_collector = PodLogCollector(
            pod_name=pod_name,
            namespace_name=self.name,
            read_pod_log_fn=self._api.core.read_namespaced_pod_log,
            stop_event=log_stop_event,
            log_path=log_path,
            log_to_stdout=log_to_stdout,
            log_timestamps=log_timestamps,
        )
        pod_log_collector.start()
        return pod_log_collector

    def pretty_format_statuses(
        self,
        k8s_objects: List[Optional[object]],
        *,
        highlight: bool = True,
    ) -> str:
        return "\n".join(
            self.pretty_format_status(k8s_object, highlight=highlight)
            for k8s_object in k8s_objects
        )

    def pretty_format_status(
        self,
        k8s_object: Optional[object],
        highlight: bool = True,
    ) -> str:
        if k8s_object is None:
            return "No data"

        result = []
        metadata: Optional[V1ObjectMeta] = None
        if isinstance(getattr(k8s_object, "metadata", None), V1ObjectMeta):
            # Parse the name if present.
            metadata: V1ObjectMeta = k8s_object.metadata

        # Parse name if, present, but always indicate unsuccessful parse.
        name = metadata.name if metadata else "Can't parse resource name"
        result.append(f"Resource name: {name}")

        # Add kubernetes kind (resource type) if present.
        if hasattr(k8s_object, "kind"):
            result.append(f"Resource kind: {k8s_object.kind}")

        # Add the timestamps if present.
        if metadata and metadata.creation_timestamp:
            result.append(
                f"Created: {metadata.creation_timestamp};"
                f" {_helper_datetime.ago(metadata.creation_timestamp)}"
            )
        if metadata and metadata.deletion_timestamp:
            # TODO(sergiitk): Handle the case with deletion_timestamp is in
            #  the future, (e.g. waiting on prestop while in grace period).
            result.append(
                f"Deletion requested: {metadata.deletion_timestamp};"
                f" {_helper_datetime.ago(metadata.deletion_timestamp)}"
            )

        # Pretty-print the status if present.
        result.append("")
        if hasattr(k8s_object, "status"):
            try:
                status = self._pretty_format(
                    k8s_object.status.to_dict(),
                    highlight=highlight,
                )
            except Exception as e:  # pylint: disable=broad-except
                # Catching all exceptions because not printing the status
                # isn't as important as the system under test.
                status = f"Can't parse resource status: {e}"
        else:
            status = "Can't parse resource status"
        result.append(status)

        return "\n".join(result) + "\n"

    def pretty_format_metadata(
        self,
        k8s_object: Optional[object],
        *,
        highlight: bool = True,
        managed_fields: bool = False,
    ) -> str:
        if k8s_object is None:
            return "No data"

        # Parse the name if present.
        if not hasattr(k8s_object, "metadata"):
            return "Object metadata missing"

        name = k8s_object.metadata.name or "Can't parse resource name"

        # Pretty-print metadata.
        try:
            metadata_dict: dict = k8s_object.metadata.to_dict()
            # Don't print manged fields by default. Lots of noise with no value.
            if not managed_fields:
                metadata_dict.pop("managed_fields", None)
            metadata = self._pretty_format(metadata_dict, highlight=highlight)
        except Exception as e:  # pylint: disable=broad-except
            # Catching all exceptions because not printing the metadata
            # isn't as important as the system under test.
            metadata = f"Can't parse resource metadata: {e}"

        # Return the name of k8s object, and its pretty-printed status.
        return f"{name}:\n{metadata}\n"

    def _pretty_format(
        self,
        data: dict,
        *,
        highlight: bool = True,
    ) -> str:
        """Return a string with pretty-printed yaml data from a python dict."""
        yaml_out: str = yaml.dump(data, explicit_start=True, explicit_end=True)
        return self._highlighter.highlight(yaml_out) if highlight else yaml_out

    @classmethod
    def _check_service_neg_status_annotation(
        cls, service: Optional[V1Service]
    ) -> bool:
        return (
            isinstance(service, V1Service)
            and cls.NEG_STATUS_ANNOTATION in service.metadata.annotations
        )

    @classmethod
    def _pod_started(cls, pod: V1Pod) -> bool:
        return isinstance(pod, V1Pod) and pod.status.phase not in (
            "Pending",
            "Unknown",
        )

    @classmethod
    def _replicas_available(cls, deployment: V1Deployment, count: int) -> bool:
        return (
            isinstance(deployment, V1Deployment)
            and deployment.status.available_replicas is not None
            and deployment.status.available_replicas >= count
        )

    @classmethod
    def _namespace_active(cls, namespace: V1Namespace) -> bool:
        return (
            isinstance(namespace, V1Namespace)
            and namespace.status.phase == "Active"
        )

    def wait_for_namespace_active(
        self,
        timeout: _timedelta = WAIT_SHORT_TIMEOUT,
        retry_wait: _timedelta = WAIT_SHORT_SLEEP,
    ) -> None:
        logger.info("Waiting for namespace %s to become active", self.name)
        retryer = retryers.constant_retryer(
            wait_fixed=retry_wait,
            timeout=timeout,
            check_result=self._namespace_active,
        )
        try:
            retryer(self.get)
        except retryers.RetryError as retry_err:
            result = retry_err.result()
            retry_err.add_note(
                f"Timeout {timeout} (h:mm:ss) waiting for namespace"
                f" {self.name} to become active. Namespace status:\n"
                f"{self.pretty_format_status(result, highlight=False)}"
            )
            raise
