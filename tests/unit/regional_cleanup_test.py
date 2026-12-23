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
"""Offline tests for regional AppNet cleanup."""
import datetime
import time
from unittest import mock

from absl import flags
from absl.testing import absltest
from absl.testing import flagsaver
from absl.testing import parameterized
from googleapiclient import errors
import httplib2

from bin.cleanup import cleanup
from framework.infrastructure import k8s
from framework.infrastructure import traffic_director

_SUFFIX = "20260102-0000-abcde"
_SUFFIX_2 = "20260103-0000-fghij"
_PREFIX = "psm-interop"
_PROJECT = "test-project"
_REGION = "us-west1"
_ZONE = "us-west1-b"
_PARENT = f"projects/{_PROJECT}/locations/{_REGION}"
_BACKEND = f"{_PREFIX}-backend-service-{_SUFFIX}"
_ROUTE = f"{_PARENT}/grpcRoutes/{_PREFIX}-grpc-route-{_SUFFIX}"
_MESH = f"{_PARENT}/meshes/{_PREFIX}-mesh-{_SUFFIX}"
_HC = f"{_PREFIX}-health-check-{_SUFFIX}"
_URL = (
    f"https://www.googleapis.com/compute/v1/projects/{_PROJECT}"
    f"/global/healthChecks/{_HC}"
)
_NEG_URL = (
    f"https://www.googleapis.com/compute/v1/projects/{_PROJECT}/zones/{_ZONE}"
    f"/networkEndpointGroups/{_PREFIX}-server-{_SUFFIX}-psm-grpc-server"
)
_OLD = "2026-01-02T00:00:00Z"
_OLD_NANOS = "2026-01-02T00:00:00.838914596Z"
_NEW = "2026-01-06T00:00:00Z"


def _error(status):
    return errors.HttpError(httplib2.Response({"status": str(status)}), b"")


def _make_resources(suffix, *, include_neg=True):
    hc_name = f"{_PREFIX}-health-check-{suffix}"
    hc_url = (
        f"https://www.googleapis.com/compute/v1/projects/{_PROJECT}"
        f"/global/healthChecks/{hc_name}"
    )
    backend_name = f"{_PREFIX}-backend-service-{suffix}"
    mesh_name = f"{_PARENT}/meshes/{_PREFIX}-mesh-{suffix}"
    route_name = f"{_PARENT}/grpcRoutes/{_PREFIX}-grpc-route-{suffix}"
    backend = {
        "name": backend_name,
        "healthChecks": [hc_url],
        "loadBalancingScheme": "INTERNAL_SELF_MANAGED",
        "protocol": "GRPC",
        "creationTimestamp": _OLD,
    }
    if include_neg:
        backend["backends"] = [
            {
                "group": (
                    f"https://www.googleapis.com/compute/v1/projects/"
                    f"{_PROJECT}/zones/{_ZONE}/networkEndpointGroups/"
                    f"{_PREFIX}-server-{suffix}-psm-grpc-server"
                )
            }
        ]
    mesh = {"name": mesh_name, "createTime": _OLD_NANOS}
    route = {
        "name": route_name,
        "meshes": [mesh_name],
        "rules": [
            {
                "action": {
                    "destinations": [
                        {
                            "serviceName": (
                                f"{_PARENT}/backendServices/{backend_name}"
                            )
                        }
                    ]
                }
            }
        ],
        "createTime": _OLD_NANOS,
    }
    health_check = {
        "name": hc_name,
        "selfLink": hc_url,
        "creationTimestamp": _OLD,
    }
    return health_check, backend, mesh, route


class RegionalCleanupTest(parameterized.TestCase):
    def setUp(self):
        super().setUp()
        self.enter_context(
            flagsaver.flagsaver(td_regions=[_REGION], mode="td_no_legacy")
        )
        self.enter_context(
            mock.patch.object(
                cleanup, "_CLEANUP_RESULT", cleanup.CleanupResult()
            )
        )
        self.enter_context(
            mock.patch.object(
                cleanup,
                "get_expire_timestamp",
                return_value=datetime.datetime(
                    2026, 1, 5, tzinfo=datetime.timezone.utc
                ),
            )
        )
        self.enter_context(
            mock.patch.object(
                cleanup,
                "KEEP_CONFIG",
                {
                    "gke_framework": {"suffix": []},
                    "gce_framework": {"suffix": []},
                },
            )
        )
        self.api = self.enter_context(
            mock.patch.object(cleanup.gcp.api, "GcpApiManager")
        ).return_value
        self.backend = {
            "name": _BACKEND,
            "healthChecks": [_URL],
            "backends": [{"group": _NEG_URL}],
            "loadBalancingScheme": "INTERNAL_SELF_MANAGED",
            "protocol": "GRPC",
            "creationTimestamp": _OLD,
        }
        self.mesh = {"name": _MESH, "createTime": _OLD_NANOS}
        self.destination = {
            "serviceName": f"{_PARENT}/backendServices/{_BACKEND}"
        }
        self.route = {
            "name": _ROUTE,
            "meshes": [_MESH],
            "rules": [{"action": {"destinations": [self.destination]}}],
            "createTime": _OLD_NANOS,
        }
        self.health_check = {
            "name": _HC,
            "selfLink": _URL,
            "creationTimestamp": _OLD,
        }
        compute = self.api.compute.return_value
        compute.healthChecks.return_value.list.return_value.execute.return_value = {
            "items": [self.health_check]
        }
        self.backends = compute.regionBackendServices.return_value
        locations = (
            self.api.networkservices.return_value.projects.return_value.locations.return_value
        )
        self.routes = locations.grpcRoutes.return_value
        self.meshes = locations.meshes.return_value
        self.routes.get.return_value.execute.side_effect = [
            self.route,
            _error(404),
        ]
        self.meshes.get.return_value.execute.side_effect = [
            self.mesh,
            _error(404),
        ]
        self.backends.get.return_value.execute.side_effect = [
            self.backend,
            _error(404),
        ]
        self.actions = mock.Mock()
        for cls, method in (
            (
                cleanup.gcp.network_services.NetworkServicesV1,
                "delete_grpc_route",
            ),
            (cleanup.gcp.network_services.NetworkServicesV1, "delete_mesh"),
            (cleanup.gcp.compute.ComputeV1, "delete_backend_service"),
            (traffic_director.TrafficDirectorManager, "cleanup"),
            (traffic_director.TrafficDirectorSecureManager, "cleanup"),
            (traffic_director.TrafficDirectorAppNetManager, "cleanup"),
        ):
            action = self.enter_context(mock.patch.object(cls, method))
            self.actions.attach_mock(
                action, cls.__name__ if method == "cleanup" else method
            )

    def _run(self, dry_run=False, compute_api_version="v1"):
        cleanup.find_and_remove_leaked_td_resources(
            dry_run,
            _PROJECT,
            "network",
            compute_api_version=compute_api_version,
        )

    def test_regional_chain_before_global_cleanup(self):
        self._run()
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 0)
        self.backends.get.assert_called_with(
            project=_PROJECT, region=_REGION, backendService=_BACKEND
        )
        self.routes.get.assert_called_with(name=_ROUTE)
        self.meshes.get.assert_called_with(name=_MESH)
        self.assertEqual(
            self.actions.mock_calls,
            [
                mock.call.delete_grpc_route(
                    f"{_PREFIX}-grpc-route-{_SUFFIX}", location=_REGION
                ),
                mock.call.delete_mesh(
                    f"{_PREFIX}-mesh-{_SUFFIX}", location=_REGION
                ),
                mock.call.delete_backend_service(_BACKEND, region=_REGION),
                mock.call.TrafficDirectorSecureManager(force=True),
                mock.call.TrafficDirectorAppNetManager(force=True),
                mock.call.TrafficDirectorManager(force=True),
            ],
        )

    @parameterized.parameters((None,), ([],))
    def test_regional_chain_with_zero_negs_si4cr_style(self, backends_value):
        if backends_value is None:
            self.backend.pop("backends", None)
        else:
            self.backend["backends"] = backends_value
        self._run()
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 0)
        self.assertLen(self.actions.mock_calls, 6)

    def test_no_opt_in_keeps_global_behavior(self):
        with flagsaver.flagsaver(td_regions=[]):
            self._run()
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 0)
        self.backends.get.assert_not_called()
        self.assertLen(self.actions.mock_calls, 3)

    def test_protected_and_unmatched_resources_skipped(self):
        self.health_check["creationTimestamp"] = _NEW
        self._run()
        self.health_check["creationTimestamp"] = _OLD
        self.health_check["name"] = "other-" + _HC
        self._run()
        self.health_check["name"] = "interop-psm-url-map-health-check"
        self._run()
        self.health_check["name"] = _HC
        cleanup.KEEP_CONFIG["gke_framework"]["suffix"].append(_SUFFIX)
        self._run()
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 0)
        self.backends.get.assert_not_called()
        self.assertEmpty(self.actions.mock_calls)

    def test_dry_run_evaluates_rules_and_previews_regional_without_deleting(
        self,
    ):
        kept_suffix = "20260101-0000-kept1"
        cleanup.KEEP_CONFIG["gke_framework"]["suffix"].append(kept_suffix)
        compute = self.api.compute.return_value
        compute.healthChecks.return_value.list.return_value.execute.return_value = {
            "items": [
                {
                    "name": "interop-psm-url-map-health-check",
                    "selfLink": "https://www.googleapis.com/compute/v1/projects/test-project/global/healthChecks/interop-psm-url-map-health-check",
                    "creationTimestamp": _OLD,
                },
                {
                    "name": f"{_PREFIX}-health-check-{kept_suffix}",
                    "selfLink": f"https://www.googleapis.com/compute/v1/projects/test-project/global/healthChecks/{_PREFIX}-health-check-{kept_suffix}",
                    "creationTimestamp": _OLD,
                },
                self.health_check,
                {
                    "name": "test-hc12345",
                    "selfLink": "https://www.googleapis.com/compute/v1/projects/test-project/global/healthChecks/test-hc12345",
                    "creationTimestamp": _OLD,
                },
            ]
        }
        self.backends.get.return_value.execute.side_effect = [self.backend]
        self.routes.get.return_value.execute.side_effect = [self.route]
        self.meshes.get.return_value.execute.side_effect = [self.mesh]
        exec_gcloud = self.enter_context(
            mock.patch.object(
                cleanup,
                "exec_gcloud",
                return_value=[{"name": "test-template12345"}],
            )
        )
        with flagsaver.flagsaver(mode="td"):
            with self.assertLogs(cleanup.logger, level="INFO") as logs:
                self._run(dry_run=True)

        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 0)
        self.backends.get.assert_called_once_with(
            project=_PROJECT, region=_REGION, backendService=_BACKEND
        )
        self.routes.get.assert_called_once_with(name=_ROUTE)
        self.meshes.get.assert_called_once_with(name=_MESH)
        self.assertEmpty(self.actions.mock_calls)
        exec_gcloud.assert_called_once_with(
            _PROJECT, "compute", "instance-templates", "list"
        )
        self.assertTrue(
            any(
                "[Dry Run] Would delete regional AppNet resources" in msg
                and _ROUTE in msg
                and _MESH in msg
                and _BACKEND in msg
                for msg in logs.output
            )
        )

    @parameterized.parameters("global", "us-west1-b", "us-west1,global", "*")
    def test_rejects_unscoped_regions(self, invalid):
        with self.assertRaises(flags.IllegalFlagValueError):
            with flagsaver.as_parsed(td_regions=invalid):
                self._run()
        self.assertEmpty(self.actions.mock_calls)

    def test_checks_each_selected_region_once(self):
        self.backends.get.return_value.execute.side_effect = _error(404)
        with flagsaver.as_parsed(td_regions="us-west1,us-east1,us-west1"):
            self._run()
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 0)
        self.assertEqual(
            [
                call.kwargs["region"]
                for call in self.backends.get.call_args_list
            ],
            ["us-west1", "us-east1"],
        )

    def test_custom_suffix_is_not_a_regional_candidate(self):
        self.health_check["name"] = f"{_PREFIX}-health-check-custom"
        self._run()
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 0)
        self.backends.get.assert_not_called()
        self.assertLen(self.actions.mock_calls, 3)

    def test_absent_backend_does_not_trigger_regional_cleanup(self):
        self.backends.get.return_value.execute.side_effect = _error(404)
        self._run()
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 0)
        self.routes.get.assert_not_called()
        self.assertLen(self.actions.mock_calls, 3)

    def test_already_removed_route_and_mesh(self):
        self.routes.get.return_value.execute.side_effect = _error(404)
        self.meshes.get.return_value.execute.side_effect = _error(404)
        self._run()
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 0)
        self.assertEqual(
            self.actions.mock_calls[0],
            mock.call.delete_backend_service(_BACKEND, region=_REGION),
        )
        self.assertLen(self.actions.mock_calls, 4)

    def test_route_absent_but_mesh_and_backend_present(self):
        self.routes.get.return_value.execute.side_effect = _error(404)
        self._run()
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 0)
        self.assertEqual(
            self.actions.mock_calls[:2],
            [
                mock.call.delete_mesh(
                    f"{_PREFIX}-mesh-{_SUFFIX}", location=_REGION
                ),
                mock.call.delete_backend_service(_BACKEND, region=_REGION),
            ],
        )
        self.assertLen(self.actions.mock_calls, 5)

    @parameterized.parameters(
        ("backend", "healthChecks", ["unrelated"]),
        ("backend", "healthChecks", [_URL, _URL]),
        ("backend", "healthChecks", "not-a-list"),
        ("backend", "protocol", "HTTP"),
        ("backend", "loadBalancingScheme", "EXTERNAL"),
        ("backend", "creationTimestamp", _NEW),
        ("backend", "creationTimestamp", None),
        ("backend", "creationTimestamp", "2026-01-02T00:00:00"),
        ("backend", "backends", "not-a-list"),
        (
            "backend",
            "backends",
            [
                {
                    "group": (
                        f"https://www.googleapis.com/compute/v1/projects/"
                        f"{_PROJECT}/zones/{_ZONE}/networkEndpointGroups/"
                        f"{_PREFIX}-server-{_SUFFIX_2}-psm-grpc-server"
                    )
                }
            ],
        ),
        (
            "backend",
            "backends",
            [
                {
                    "group": (
                        f"https://www.googleapis.com/compute/v1/projects/"
                        f"{_PROJECT}/zones/us-central1-a/networkEndpointGroups/"
                        f"{_PREFIX}-server-{_SUFFIX}-psm-grpc-server"
                    )
                }
            ],
        ),
        (
            "backend",
            "backends",
            [
                {
                    "group": (
                        f"https://www.googleapis.com/compute/v1/projects/"
                        f"{_PROJECT}/zones/{_ZONE}/instanceGroups/mig-1"
                    )
                }
            ],
        ),
        ("route", "createTime", _NEW),
        ("route", "createTime", None),
        ("route", "gateways", ["different"]),
        ("route", "meshes", ["different"]),
        ("route", "rules", []),
        ("route", "rules", [{}]),
        ("route", "rules", [{"action": {}}]),
        ("route", "rules", [{"action": {"destinations": []}}]),
        ("route", "rules", [{"action": {"destinations": [{}]}}]),
        ("destination", "serviceName", "other"),
        ("mesh", "name", f"{_PARENT}/meshes/other"),
        ("mesh", "createTime", _NEW),
        ("mesh", "createTime", None),
        ("health_check", "selfLink", None),
        ("health_check", "selfLink", "https://example.org/wrong/path"),
    )
    def test_fails_closed_before_any_deletion(self, resource, field, value):
        getattr(self, resource)[field] = value
        self._run()
        self.assertEmpty(self.actions.mock_calls)
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 1)
        self.assertIn(_HC, cleanup._CLEANUP_RESULT.format_messages())

    def test_missing_route_rules_raises_value_error_not_key_error(self):
        self.route.pop("rules")
        with self.assertRaises(ValueError):
            cleanup.cleanup_td_for_gke(
                project=_PROJECT,
                prefix=_PREFIX,
                suffix=_SUFFIX,
                network="network",
                health_check_url=_URL,
            )
        self.assertEmpty(self.actions.mock_calls)

    def test_lookup_403_is_not_absence_and_not_retried(self):
        self.backends.get.return_value.execute.side_effect = _error(403)
        self._run()
        self.assertEmpty(self.actions.mock_calls)
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 1)
        self.assertEqual(self.backends.get.return_value.execute.call_count, 1)

    def test_transient_503_retried_in_get_if_present(self):
        self.enter_context(mock.patch.object(time, "sleep"))
        self.backends.get.return_value.execute.side_effect = [
            _error(503),
            _error(503),
            self.backend,
            _error(404),
        ]
        self._run()
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 0)
        self.assertEqual(self.backends.get.return_value.execute.call_count, 4)
        self.assertLen(self.actions.mock_calls, 6)

    def test_persistent_503_fails_closed_after_retries(self):
        self.enter_context(mock.patch.object(time, "sleep"))
        self.backends.get.return_value.execute.side_effect = _error(503)
        self._run()
        self.assertEmpty(self.actions.mock_calls)
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 1)
        self.assertGreater(self.backends.get.return_value.execute.call_count, 1)

    def test_unsuccessful_route_deletion_stops_before_dependency(self):
        self.routes.get.return_value.execute.side_effect = [
            self.route,
            self.route,
        ]
        self._run()
        self.assertLen(self.actions.mock_calls, 1)
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 1)
        self.assertIn(
            "still present", cleanup._CLEANUP_RESULT.format_messages()
        )

    def test_mesh_delete_refusal_stops_before_backend_deletion(self):
        self.meshes.get.return_value.execute.side_effect = [
            self.mesh,
            self.mesh,
        ]
        self._run()
        self.assertEqual(
            self.actions.mock_calls,
            [
                mock.call.delete_grpc_route(
                    f"{_PREFIX}-grpc-route-{_SUFFIX}", location=_REGION
                ),
                mock.call.delete_mesh(
                    f"{_PREFIX}-mesh-{_SUFFIX}", location=_REGION
                ),
            ],
        )
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 1)
        self.assertIn(
            "still present", cleanup._CLEANUP_RESULT.format_messages()
        )

    def test_exception_isolation_continues_remaining_hcs_and_legacy(self):
        hc1, bad_backend, _, _ = _make_resources(_SUFFIX, include_neg=True)
        bad_backend["protocol"] = "HTTP"
        hc2, good_backend, good_mesh, good_route = _make_resources(
            _SUFFIX_2, include_neg=True
        )
        compute = self.api.compute.return_value
        compute.healthChecks.return_value.list.return_value.execute.return_value = {
            "items": [hc1, hc2]
        }
        self.backends.get.return_value.execute.side_effect = [
            bad_backend,
            good_backend,
            _error(404),
        ]
        self.routes.get.return_value.execute.side_effect = [
            good_route,
            _error(404),
        ]
        self.meshes.get.return_value.execute.side_effect = [
            good_mesh,
            _error(404),
        ]
        exec_gcloud = self.enter_context(
            mock.patch.object(
                cleanup,
                "exec_gcloud",
                side_effect=[
                    [{"name": "test-template-legacy1"}],
                    *[None] * 14,
                ],
            )
        )
        with flagsaver.flagsaver(mode="td"):
            self._run()

        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 1)
        self.assertIn(hc1["name"], cleanup._CLEANUP_RESULT.format_messages())
        self.assertEqual(
            self.actions.mock_calls,
            [
                mock.call.delete_grpc_route(
                    f"{_PREFIX}-grpc-route-{_SUFFIX_2}", location=_REGION
                ),
                mock.call.delete_mesh(
                    f"{_PREFIX}-mesh-{_SUFFIX_2}", location=_REGION
                ),
                mock.call.delete_backend_service(
                    f"{_PREFIX}-backend-service-{_SUFFIX_2}", region=_REGION
                ),
                mock.call.TrafficDirectorSecureManager(force=True),
                mock.call.TrafficDirectorAppNetManager(force=True),
                mock.call.TrafficDirectorManager(force=True),
            ],
        )
        self.assertEqual(
            exec_gcloud.call_args_list[0],
            mock.call(_PROJECT, "compute", "instance-templates", "list"),
        )
        self.assertIn(
            mock.call(
                _PROJECT,
                "compute",
                "instance-templates",
                "delete",
                "test-template-legacy1",
            ),
            exec_gcloud.call_args_list,
        )

    def test_compute_api_version_honored_and_hc_url_normalized(self):
        self.health_check["selfLink"] = (
            f"https://compute.googleapis.com/compute/beta/projects/{_PROJECT}"
            f"/global/healthChecks/{_HC}"
        )
        self.backend["healthChecks"] = [_URL]
        self._run(compute_api_version="v1beta")
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 0)
        self.assertTrue(
            all(
                call == mock.call("v1beta")
                for call in self.api.compute.call_args_list
            )
        )
        self.assertLen(self.actions.mock_calls, 6)

    def test_empty_health_check_list_without_items_key(self):
        compute = self.api.compute.return_value
        compute.healthChecks.return_value.list.return_value.execute.return_value = (
            {}
        )
        self._run()
        self.assertEqual(cleanup._CLEANUP_RESULT.error_count, 0)
        self.assertEmpty(self.actions.mock_calls)

    def test_namespace_retry_uses_configured_sleep_not_timeout(self):
        ns = k8s.KubernetesNamespace(mock.Mock(), "test")
        ns.wait_for_namespace_deleted_sleep_sec = 3
        ns.wait_for_namespace_deleted_timeout_sec = 60
        with mock.patch.object(k8s.retryers, "constant_retryer") as retry:
            ns.wait_for_namespace_deleted()
        self.assertEqual(
            retry.call_args.kwargs["wait_fixed"], datetime.timedelta(seconds=3)
        )
        self.assertEqual(
            retry.call_args.kwargs["timeout"], datetime.timedelta(seconds=60)
        )


if __name__ == "__main__":
    absltest.main()
