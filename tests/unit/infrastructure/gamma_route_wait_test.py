# Copyright 2026 gRPC authors.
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
import datetime
from unittest import mock

from absl.testing import absltest
from kubernetes import client
from kubernetes.dynamic import resource as dynamic_res

from framework.helpers import retryers
from framework.infrastructure import k8s
from framework.test_app.runners.k8s import gamma_server_runner


def _make_namespace() -> tuple[k8s.KubernetesNamespace, mock.MagicMock]:
    api = mock.MagicMock(spec=k8s.KubernetesApiManager)
    api.core = mock.MagicMock(spec=client.CoreV1Api)
    api._execute.side_effect = lambda method, *args, **kwargs: method(
        *args, **kwargs
    )
    return k8s.KubernetesNamespace(api, "psm-csm-test-ns"), api


class GammaRouteAnnotationWaitTest(absltest.TestCase):
    def test_retries_when_route_is_none_then_succeeds(self):
        ns, _ = _make_namespace()
        unannotated = dynamic_res.ResourceInstance(
            None,
            {
                "apiVersion": "gateway.networking.k8s.io/v1",
                "kind": "GRPCRoute",
                "metadata": {
                    "name": "route-grpcroute-server",
                    "annotations": {"other": "value"},
                },
            },
        )
        annotated = dynamic_res.ResourceInstance(
            None,
            {
                "apiVersion": "gateway.networking.k8s.io/v1",
                "kind": "GRPCRoute",
                "metadata": {
                    "name": "route-grpcroute-server",
                    "annotations": {
                        k8s.KubernetesNamespace.MESH_ANNOTATION: "m"
                    },
                },
            },
        )
        ns.get_gamma_route = mock.Mock(
            side_effect=[None, unannotated, annotated]
        )

        ns.wait_for_mesh_annotation_on_gamma_route(
            name="route-grpcroute-server",
            kind=k8s.RouteKind.GRPC,
            timeout_sec=5,
            wait_sec=0,
        )

        self.assertEqual(ns.get_gamma_route.call_count, 3)
        ns.get_gamma_route.assert_called_with(
            "route-grpcroute-server", kind=k8s.RouteKind.GRPC
        )

    def test_timeout_logs_route_status_and_events(self):
        ns, api = _make_namespace()
        unannotated = dynamic_res.ResourceInstance(
            None,
            {
                "apiVersion": "gateway.networking.k8s.io/v1beta1",
                "kind": "HTTPRoute",
                "metadata": {"name": "route-httproute-server"},
                "status": {
                    "parents": [
                        {
                            "conditions": [
                                {
                                    "type": "Accepted",
                                    "status": "False",
                                    "reason": "SyncerError",
                                    "message": "Failed to sync GCE resources",
                                }
                            ]
                        }
                    ]
                },
            },
        )
        ns.get_gamma_route = mock.Mock(return_value=unannotated)
        event = client.CoreV1Event(
            involved_object=client.V1ObjectReference(
                kind="HTTPRoute", name="route-httproute-server"
            ),
            metadata=client.V1ObjectMeta(name="evt-1"),
            type="Warning",
            reason="Sync",
            message="Error calling GCESync",
            count=2,
            last_timestamp=datetime.datetime(
                2026, 12, 23, 11, 35, 45, tzinfo=datetime.timezone.utc
            ),
        )
        api.core.list_namespaced_event.return_value = client.CoreV1EventList(
            items=[event]
        )

        with self.assertRaises(retryers.RetryError) as ctx:
            ns.wait_for_mesh_annotation_on_gamma_route(
                name="route-httproute-server",
                kind=k8s.RouteKind.HTTP,
                timeout_sec=0,
                wait_sec=0,
            )

        err_text = str(ctx.exception)
        self.assertIn(
            "The Gamma route wasn't attached a mesh annotation.", err_text
        )
        self.assertIn("SyncerError", err_text)
        self.assertIn("Failed to sync GCE resources", err_text)
        self.assertIn("Warning Sync (x2): Error calling GCESync", err_text)
        api.core.list_namespaced_event.assert_called_once_with(
            "psm-csm-test-ns",
            field_selector=(
                "involvedObject.name=route-httproute-server,"
                "involvedObject.kind=HTTPRoute"
            ),
        )

    def test_timeout_diagnostic_errors_do_not_mask_retry_error(self):
        ns, api = _make_namespace()
        ns.get_gamma_route = mock.Mock(return_value=None)
        api.core.list_namespaced_event.side_effect = RuntimeError("rbac denied")

        with self.assertRaises(retryers.RetryError) as ctx:
            ns.wait_for_mesh_annotation_on_gamma_route(
                name="route-httproute-server",
                kind=k8s.RouteKind.HTTP,
                timeout_sec=0,
                wait_sec=0,
            )

        err_text = str(ctx.exception)
        self.assertIn("Route not found", err_text)
        self.assertIn("Failed to fetch events: rbac denied", err_text)

    def test_gamma_server_runner_passes_route_kind_and_15m_timeout(self):
        runner = mock.create_autospec(
            gamma_server_runner.GammaServerRunner, instance=True
        )
        runner.deployment_name = "psm-grpc-server"
        runner.service_name = "psm-grpc-server"
        runner.frontend_service_name = "psm-csm-frontend"
        runner.route_kind = k8s.RouteKind.GRPC
        runner.route_name = "route-grpcroute-psm-grpc-server"
        runner.reuse_service = False
        runner.service = None
        runner.service_template = "gamma/service.yaml"
        runner.gcp_neg_name = "neg"
        runner.enable_workload_identity = False
        runner.deployment_template = "server.deployment.yaml"
        runner.image_name = "img"
        runner.app_label = "app"
        runner.service_account_name = "sa"
        runner.td_bootstrap_image = "boot"
        runner.xds_server_uri = None
        runner.network = "default"
        runner.deployment_args = mock.Mock(as_dict=mock.Mock(return_value={}))
        runner.k8s_namespace = mock.MagicMock(spec=k8s.KubernetesNamespace)
        runner.k8s_namespace.name = "psm-csm-test-ns"
        runner._get_default_maintenance_port.return_value = 8080
        runner._make_servers_for_deployment.return_value = ["srv"]

        with mock.patch.object(
            gamma_server_runner.k8s_base_runner.KubernetesBaseRunner, "run"
        ):
            result = gamma_server_runner.GammaServerRunner.run(
                runner, route_template="gamma/route_grpc.yaml"
            )

        self.assertEqual(result, ["srv"])
        runner.k8s_namespace.wait_for_mesh_annotation_on_gamma_route.assert_called_once_with(
            name="route-grpcroute-psm-grpc-server",
            kind=k8s.RouteKind.GRPC,
            timeout_sec=datetime.timedelta(minutes=15).total_seconds(),
        )


if __name__ == "__main__":
    absltest.main()
