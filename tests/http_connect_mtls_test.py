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
import logging
from typing import TypeAlias

from absl import flags
from absl.testing import absltest
from typing_extensions import override

from framework import xds_flags
from framework import xds_k8s_testcase
from framework.infrastructure import gcp
from framework.infrastructure import k8s
from framework.infrastructure import traffic_director
from framework.rpc import grpc_channelz
from framework.test_app.runners.k8s import k8s_xds_client_runner
from framework.test_app.runners.k8s import k8s_xds_server_runner

logger = logging.getLogger(__name__)
flags.adopt_module_key_flags(xds_k8s_testcase)

_XdsTestServer = xds_k8s_testcase.XdsTestServer
_XdsTestClient = xds_k8s_testcase.XdsTestClient
_SecurityMode = xds_k8s_testcase.SecurityXdsKubernetesTestCase.SecurityMode
_ChannelzSocket = grpc_channelz.Socket
KubernetesServerRunner = k8s_xds_server_runner.KubernetesServerRunner
KubernetesClientRunner: TypeAlias = k8s_xds_client_runner.KubernetesClientRunner
ClientDeploymentArgs: TypeAlias = k8s_xds_client_runner.ClientDeploymentArgs


class HttpConnectSecurityTest(xds_k8s_testcase.SecurityXdsKubernetesTestCase):
    """HTTP CONNECT over a multi-network mesh, secured with mTLS.

    The client (in --network) reaches the server (in --server_network) through
    the PSC endpoint -> SWP gateway HTTP CONNECT tunnel. Traffic Director nests
    the UpstreamTlsContext (from the ClientTlsPolicy) inside the
    Http11ProxyUpstreamTransport, so the gRPC client first establishes the L4
    proxy tunnel, then performs the mTLS handshake with the server inside it.
    """

    server_runner: KubernetesServerRunner
    client_runner: KubernetesClientRunner
    server_network: str
    forward_proxy_service_attachment: str
    enable_http_connect: bool
    expected_http_connect_proxy: str
    expected_proxy_ip: str
    expected_proxy_port: int
    region: str

    @classmethod
    def setUpClass(cls):
        """Hook method for setting up class fixture before running tests in
        the class.
        """
        super().setUpClass()
        if cls.secondary_k8s_api_manager is None:
            raise ValueError(
                "HTTP CONNECT tests require --secondary_kube_context pointing "
                "to the server GKE cluster in --server_network."
            )
        cls.server_network = xds_flags.SERVER_NETWORK.value
        cls.forward_proxy_service_attachment = (
            xds_flags.FORWARD_PROXY_SERVICE_ATTACHMENT.value
        )
        cls.enable_http_connect = xds_flags.ENABLE_HTTP_CONNECT.value
        cls.expected_http_connect_proxy = (
            xds_flags.EXPECTED_HTTP_CONNECT_PROXY.value
        )
        (
            cls.expected_proxy_ip,
            expected_proxy_port_str,
        ) = cls.expected_http_connect_proxy.split(":")
        cls.expected_proxy_port = int(expected_proxy_port_str)
        cls.region = xds_flags.HTTP_CONNECT_REGION.value

    @override
    def initTrafficDirectorManager(
        self,
    ) -> traffic_director.TrafficDirectorSecureManager:
        td = super().initTrafficDirectorManager()

        # Mesh.forwardProxyServiceAttachments is only available in v1alpha1.
        td.netsvc = gcp.network_services.NetworkServicesAlpha1(
            self.gcp_api_manager, self.project
        )
        return td

    @override
    def initKubernetesServerRunner(self, **kwargs) -> KubernetesServerRunner:
        # Server runs in the secondary cluster, located in --server_network.
        return KubernetesServerRunner(
            k8s.KubernetesNamespace(
                self.secondary_k8s_api_manager, self.server_namespace
            ),
            deployment_name=self.server_name,
            image_name=self.server_image,
            td_bootstrap_image=self.td_bootstrap_image,
            gcp_project=self.project,
            gcp_api_manager=self.gcp_api_manager,
            gcp_service_account=self.gcp_service_account,
            network=self.server_network,
            xds_server_uri=self.xds_server_uri,
            xds_server_region=self.xds_server_region,
            deployment_template="server-secure.deployment.yaml",
            debug_use_port_forwarding=self.debug_use_port_forwarding,
            enable_workload_identity=self.enable_workload_identity,
            workload_identity_iam_policy_binding=self.workload_identity_iam_policy_binding,
            **kwargs,
        )

    @override
    def initKubernetesClientRunner(self, **kwargs) -> KubernetesClientRunner:
        kwargs["deployment_args"] = ClientDeploymentArgs(
            enable_http_connect=self.enable_http_connect,
        )
        return super().initKubernetesClientRunner(**kwargs)

    def forward_proxy_service_attachment_name(self) -> str:
        return (
            f"projects/{self.project}/regions/{self.region}/"
            f"serviceAttachments/{self.forward_proxy_service_attachment}"
        )

    def server_spiffe_id(self) -> str:
        return (
            f"spiffe://{self.project}.svc.id.goog/"
            f"ns/{self.server_namespace}/sa/{self.server_name}"
        )

    # ------------------------------------------------------------------------
    # Socket pairing across the HTTP CONNECT proxy hop.
    # ------------------------------------------------------------------------

    @override
    def getConnectedSockets(  # pylint: disable=arguments-differ
        self,
        test_client: _XdsTestClient,
        test_server: _XdsTestServer,
        *,
        secure_channel: bool = False,
        match_only_port: bool = False,
    ) -> tuple[_ChannelzSocket, _ChannelzSocket]:
        """Pairs the client socket with the server socket across the proxy.

        The default pairing (server.remote == client.local) does not work
        through HTTP CONNECT: the client is connected to the PSC endpoint, and
        the server accepts a separate TCP connection originating from the SWP
        proxy-only subnet. Instead, the server socket is paired with the client
        socket using the client's mTLS identity certificate.
        """
        del match_only_port  # Not applicable to the proxied hop.
        client_sock = test_client.get_active_server_channel_socket(
            secure_channel=secure_channel
        )
        client_remote = test_client.channelz.sock_address_to_str(
            client_sock.remote
        )
        client_local = test_client.channelz.sock_address_to_str(
            client_sock.local
        )
        if client_remote != self.expected_http_connect_proxy:
            raise AssertionError(
                f"Expected the client to be connected to the HTTP CONNECT "
                f"proxy {self.expected_http_connect_proxy}, "
                f"got {client_remote}"
            )

        server_sockets: list[_ChannelzSocket] = list(
            test_server.get_test_server_sockets()
        )
        client_cert = client_sock.security.tls.local_certificate
        if client_cert:
            candidates = [
                sock
                for sock in server_sockets
                if sock.security.tls.remote_certificate == client_cert
            ]
        else:
            # Some clients don't report local certs in Channelz
            # (see --check_local_certs). Only an unambiguous pair is accepted.
            candidates = server_sockets if len(server_sockets) == 1 else []

        if not candidates:
            raise test_server.NotFound(
                f"[{test_server.hostname}] Server socket paired with "
                f"client {client_local} (via proxy {client_remote}) not found."
                f" Server sockets: "
                f"{[test_server.channelz.sock_addresses_pretty(s) for s in server_sockets]}"
            )

        server_sock = candidates[0]
        server_remote = test_server.channelz.sock_address_to_str(
            server_sock.remote
        )
        # Traffic must traverse the proxy: the server must not see the client
        # pod address as the peer.
        if server_remote == client_local:
            raise AssertionError(
                f"Server peer {server_remote} is the client pod address: "
                "traffic bypassed the HTTP CONNECT proxy."
            )
        logger.info(
            (
                "Found socket pair across HTTP CONNECT proxy: "
                "server(%s) <-> proxy <-> client(%s)"
            ),
            test_server.channelz.sock_addresses_pretty(server_sock),
            test_client.channelz.sock_addresses_pretty(client_sock),
        )
        return client_sock, server_sock

    # ------------------------------------------------------------------------
    # Tests.
    # ------------------------------------------------------------------------

    def test_mtls(self):
        """HTTP CONNECT mTLS test.

        Both client and server configured to use TLS and mTLS. The mTLS
        handshake is performed end-to-end inside the HTTP CONNECT tunnel.

        Note: as in SecurityTest, the ServerTlsPolicy, ClientTlsPolicy and
        EndpointPolicy are all created upfront, before the server starts, so
        the server receives its mTLS config from the start instead of serving
        plaintext until the EndpointPolicy propagates.
        """
        with self.subTest("00_setup_tls_policies"):
            security_settings = self.setupGrpcWithSecurity(
                server_tls=True,
                server_mtls=True,
                client_tls=True,
                client_mtls=True,
            )

        with self.subTest("01_check_preprovisioned_resources"):
            service_attachment = self.td.compute.get_service_attachment(
                self.forward_proxy_service_attachment,
                region=self.region,
            )
            self.assertPscServiceAttachmentTargetsSwpGateway(
                service_attachment,
                network=self.server_network,
                region=self.region,
                port=self.expected_proxy_port,
            )
            self.assertClientPscForwardingRule(
                service_attachment,
                network=self.network,
                region=self.region,
                expected_ip=self.expected_proxy_ip,
            )

        with self.subTest("02_create_health_check"):
            # In secure mode the test port requires mTLS; health check the
            # plaintext maintenance port instead.
            self.td.create_health_check(port=self.server_maintenance_port)

        with self.subTest("03_create_backend_service"):
            self.td.create_backend_service(
                security_settings=security_settings,
                allow_multinetwork=True,
            )

        with self.subTest("04_create_mesh"):
            body = {
                "forwardProxyServiceAttachments": [
                    self.forward_proxy_service_attachment_name(),
                ]
            }
            self.td.create_mesh(body=body)

        with self.subTest("05_create_grpc_route"):
            self.td.create_grpc_route(
                self.server_xds_host, self.server_xds_port
            )

        test_server: _XdsTestServer
        with self.subTest("06_start_test_server"):
            test_server = self.startSecureTestServer()

        with self.subTest("07_setup_server_backends"):
            self.setupServerBackends()

        test_client: _XdsTestClient
        with self.subTest("08_start_test_client"):
            test_client = self.startSecureTestClient(test_server)

        with self.subTest("09_assert_xds_config_exists"):
            self.assertXdsConfigExists(test_client)

        with self.subTest("10_assert_xds_http_connect_config"):
            xds_config = test_client.csds.fetch_client_status_parsed(
                log_level=logging.INFO
            )

            # TODO(sreenithi): Remove before raising for review
            logger.info("CSDS DumpedXdsConfig:\n%s", xds_config)

            # Only 1 cluster is expected, as there's only one backend service.
            self.assertLen(xds_config.cds, 1)
            cluster = xds_config.cds[0]
            logger.info(
                "CDS transportSocket: %s", cluster.get("transportSocket")
            )
            self.assertCdsHttpConnectMtlsTransportSocket(
                cluster, server_spiffe_id=self.server_spiffe_id()
            )

            # Only 1 endpoint is expected, as there's only one server.
            self.assertLen(xds_config.eds, 1)
            cla = xds_config.eds[0]

            self.assertLen(cla.get("endpoints", []), 1)
            endpoint = cla["endpoints"][0]

            meta = endpoint.get("metadata", {})
            self.assertEdsHttpConnectProxyAddress(
                meta, self.expected_http_connect_proxy
            )
            self.assertEdsTransportSocketNetworkType(meta)

        with self.subTest("11_assert_successful_rpcs"):
            self.assertSuccessfulRpcs(test_client)

        with self.subTest("12_assert_channelz_http_connect_address"):
            client_sock = test_client.get_active_server_channel_socket()
            remote_addr = test_client.channelz.sock_address_to_str(
                client_sock.remote
            )
            logger.info(
                "Active client socket addresses: %s",
                test_client.channelz.sock_addresses_pretty(client_sock),
            )
            self.assertEqual(remote_addr, self.expected_http_connect_proxy)

        with self.subTest("13_assert_test_app_security"):
            # Uses getConnectedSockets() overridden above to pair the sockets
            # across the proxy hop.
            self.assertTestAppSecurityWithRetry(
                _SecurityMode.MTLS, test_client, test_server
            )

        logger.info("[SUCCESS] mTLS over HTTP CONNECT confirmed.")


if __name__ == "__main__":
    absltest.main(failfast=True)
