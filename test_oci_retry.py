import base64
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import oci
import oci_retry as app


TARGET = app.Target(
    "test-region-1", "compartment", ("test:TEST-REGION-1-AD-1",), "subnet", "public subnet",
    "image", "Canonical-Ubuntu-24.04-aarch64", "test-public-key",
)
THREE_ADS = app.Target(
    "test-region-1", "compartment",
    ("test:TEST-REGION-1-AD-1", "test:TEST-REGION-1-AD-2", "test:TEST-REGION-1-AD-3"),
    "subnet", "public subnet", "image", "image-name", "test-public-key",
)
SETTINGS = app.Settings()


def service_error(status, code, message):
    return oci.exceptions.ServiceError(status, code, {}, message)


def ns(**kwargs):
    return SimpleNamespace(**kwargs)


class LaunchModelTests(unittest.TestCase):
    def test_default_request_is_the_always_free_allowance(self):
        payload = oci.util.to_dict(app.launch_details(TARGET, SETTINGS, TARGET.domains[0]))
        self.assertEqual(payload["shape"], "VM.Standard.A1.Flex")
        self.assertEqual(payload["shape_config"]["ocpus"], 2)
        self.assertEqual(payload["shape_config"]["memory_in_gbs"], 12)
        self.assertEqual(payload["source_details"]["boot_volume_size_in_gbs"], 100)
        self.assertEqual(payload["source_details"]["boot_volume_vpus_per_gb"], 10)
        self.assertTrue(payload["create_vnic_details"]["assign_public_ip"])
        self.assertTrue(payload["instance_options"]["are_legacy_imds_endpoints_disabled"])
        self.assertEqual(payload["metadata"], {"ssh_authorized_keys": TARGET.public_key})
        enabled = [
            plugin["name"] for plugin in payload["agent_config"]["plugins_config"]
            if plugin["desired_state"] == "ENABLED"
        ]
        self.assertEqual(enabled, ["Compute Instance Monitoring"])

    def test_options_flow_into_the_request(self):
        settings = app.Settings(name="vm", ocpus=1, memory_gb=6, boot_gb=60)
        payload = oci.util.to_dict(app.launch_details(TARGET, settings, TARGET.domains[0]))
        self.assertEqual(payload["display_name"], "vm")
        self.assertEqual(payload["shape_config"]["ocpus"], 1)
        self.assertEqual(payload["shape_config"]["memory_in_gbs"], 6)
        self.assertEqual(payload["source_details"]["boot_volume_size_in_gbs"], 60)

    def test_keepalive_adds_cloud_init_scaled_to_thirty_percent(self):
        settings = app.Settings(keepalive=True)
        payload = oci.util.to_dict(app.launch_details(TARGET, settings, TARGET.domains[0]))
        script = base64.b64decode(payload["metadata"]["user_data"]).decode()
        self.assertTrue(script.startswith("#cloud-config"))
        self.assertIn("CPUWeight=1", script)
        self.assertIn("CPUQuota=60%", script)
        self.assertIn("enable, --now, keepalive-cpu.service", script)

    def test_signature_ignores_the_rotating_ad(self):
        first = app.launch_details(THREE_ADS, SETTINGS, THREE_ADS.domains[0])
        second = app.launch_details(THREE_ADS, SETTINGS, THREE_ADS.domains[2])
        self.assertEqual(app.request_signature(first), app.request_signature(second))

    def test_capacity_message_is_recognized_separately_from_quota(self):
        self.assertTrue(app.capacity_error(service_error(
            500, "InternalError", "Out of capacity for shape VM.Standard.A1.Flex in availability domain AD-1."
        )))
        self.assertFalse(app.capacity_error(service_error(400, "LimitExceeded", "Shape limit reached.")))


class SettingsTests(unittest.TestCase):
    def test_more_than_the_free_allowance_needs_allow_paid(self):
        with self.assertRaisesRegex(app.ConfigurationError, "allow-paid"):
            app.Settings(ocpus=4, memory_gb=24).validate()
        app.Settings(ocpus=4, memory_gb=24, allow_paid=True).validate()

    def test_minimal_is_ubuntu_only(self):
        with self.assertRaises(app.ConfigurationError):
            app.Settings(os="oracle-linux", minimal=True).validate()

    def test_ad_list_parsing(self):
        self.assertEqual(app.ad_list("3,1,1"), (1, 3))
        with self.assertRaises(Exception):
            app.ad_list("x")

    def test_interval_floor(self):
        with self.assertRaises(Exception):
            app.positive_seconds("5")
        self.assertEqual(app.positive_seconds("30"), 30)


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state.json"
        self.oracle = Mock()
        self.oracle.preflight.return_value = 0
        self.signature = app.request_signature(
            app.launch_details(TARGET, SETTINGS, TARGET.domains[0])
        )

    def run_app(self, target=TARGET):
        with patch.object(app.time, "sleep"), patch.object(app, "wait_until_ready") as ready:
            app.run(self.oracle, target, SETTINGS, self.path, 30)
        return ready

    def test_timeout_reuses_token_and_definitive_capacity_error_allows_fresh_attempt(self):
        self.oracle.compute.launch_instance.side_effect = [
            oci.exceptions.RequestException("Lost response"),
            service_error(500, "InternalError", "Out of host capacity."),
            ns(data=ns(id="accepted-instance")),
        ]
        ready = self.run_app()
        tokens = [c.kwargs["opc_retry_token"] for c in self.oracle.compute.launch_instance.call_args_list]
        self.assertEqual(len(tokens), 3)
        self.assertEqual(tokens[0], tokens[1])
        self.assertNotEqual(tokens[1], tokens[2])
        ready.assert_called_once_with(self.oracle, TARGET, "accepted-instance", "ubuntu")
        self.assertEqual(app.read_state(self.path, self.signature)["instance_id"], "accepted-instance")

    def test_capacity_errors_rotate_ads_but_ambiguous_errors_stay_put(self):
        self.oracle.compute.launch_instance.side_effect = [
            service_error(500, "InternalError", "Out of host capacity."),
            oci.exceptions.RequestException("Lost response"),
            service_error(500, "InternalError", "Out of host capacity."),
            ns(data=ns(id="accepted-instance")),
        ]
        self.run_app(THREE_ADS)
        calls = self.oracle.compute.launch_instance.call_args_list
        ads = [app.ad_number(c.args[0].availability_domain) for c in calls]
        tokens = [c.kwargs["opc_retry_token"] for c in calls]
        self.assertEqual(ads, [1, 2, 2, 3])
        self.assertEqual(tokens[1], tokens[2])

    def test_accepted_instance_is_checked_instead_of_submitting_again(self):
        app.save_state(self.path, {"signature": self.signature, "instance_id": "accepted-instance"})
        ready = self.run_app()
        ready.assert_called_once_with(self.oracle, TARGET, "accepted-instance", "ubuntu")
        self.oracle.compute.launch_instance.assert_not_called()

    def test_quota_error_stops(self):
        self.oracle.compute.launch_instance.side_effect = service_error(
            400, "LimitExceeded", "No quota remains."
        )
        with patch.object(app.time, "sleep") as sleep:
            with self.assertRaises(oci.exceptions.ServiceError):
                app.run(self.oracle, TARGET, SETTINGS, self.path, 30)
        self.oracle.compute.launch_instance.assert_called_once()
        sleep.assert_not_called()

    def test_expiring_ambiguous_token_stops_without_launching(self):
        app.save_state(self.path, {
            "signature": self.signature, "token": "previous-unresolved-token",
            "token_time": 0, "domain": TARGET.domains[0],
        })
        with self.assertRaises(app.ConfigurationError):
            app.run(self.oracle, TARGET, SETTINGS, self.path, 30)
        self.oracle.compute.launch_instance.assert_not_called()

    def test_pending_token_for_an_unselected_ad_stops(self):
        app.save_state(self.path, {
            "signature": self.signature, "token": "pending", "token_time": 9e18,
            "domain": "test:TEST-REGION-1-AD-3",
        })
        with self.assertRaisesRegex(app.ConfigurationError, "not in the selected ADs"):
            app.run(self.oracle, TARGET, SETTINGS, self.path, 30)
        self.oracle.compute.launch_instance.assert_not_called()

    def test_different_request_with_a_pending_token_is_refused(self):
        app.save_state(self.path, {"signature": "another-request", "token": "pending", "token_time": 0})
        with self.assertRaises(app.ConfigurationError):
            app.run(self.oracle, TARGET, SETTINGS, self.path, 30)
        self.oracle.compute.launch_instance.assert_not_called()

    def test_different_request_with_nothing_in_flight_starts_fresh(self):
        app.save_state(self.path, {"signature": "older-image-request"})
        self.assertEqual(app.read_state(self.path, self.signature), {"signature": self.signature})


class ResolveTests(unittest.TestCase):
    def setUp(self):
        self.oracle = app.Oracle.__new__(app.Oracle)
        self.oracle.region = "test-region-1"
        self.oracle.tenancy = "tenancy"
        self.oracle.identity = Mock()
        self.oracle.compute = Mock()
        self.oracle.network = Mock()
        patcher = patch.object(app, "all_items", side_effect=lambda call, **kw: call(**kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_profile_region_must_be_home_region(self):
        self.oracle.identity.list_region_subscriptions.return_value = [
            ns(region_name="test-region-1", is_home_region=False),
            ns(region_name="home-region-1", is_home_region=True),
        ]
        with self.assertRaisesRegex(app.ConfigurationError, "home region \\(home-region-1\\)"):
            self.oracle.check_home_region()

    def test_ad_selection(self):
        self.oracle.identity.list_availability_domains.return_value = [
            ns(name="x:R-AD-2"), ns(name="x:R-AD-1"), ns(name="x:R-AD-3"),
        ]
        self.assertEqual(self.oracle.availability_domains(()), ("x:R-AD-1", "x:R-AD-2", "x:R-AD-3"))
        self.assertEqual(self.oracle.availability_domains((3,)), ("x:R-AD-3",))
        with self.assertRaisesRegex(app.ConfigurationError, "AD \\[4\\] not found"):
            self.oracle.availability_domains((4,))

    def test_newest_matching_image_is_chosen(self):
        self.oracle.compute.list_images.return_value = [
            ns(operating_system_version="24.04 Minimal aarch64", display_name="min-new"),
            ns(operating_system_version="24.04", display_name="full-new"),
            ns(operating_system_version="24.04", display_name="full-old"),
        ]
        self.assertEqual(self.oracle.image(app.Settings()).display_name, "full-new")
        self.assertEqual(self.oracle.image(app.Settings(minimal=True)).display_name, "min-new")
        with self.assertRaisesRegex(app.ConfigurationError, "Available versions"):
            self.oracle.image(app.Settings(os_version="20.04"))

    def test_subnet_discovery_needs_exactly_one_public_regional_subnet(self):
        self.oracle.network.list_vcns.return_value = [ns(id="vcn", lifecycle_state="AVAILABLE")]
        public = ns(id="pub", display_name="public", lifecycle_state="AVAILABLE",
                    prohibit_public_ip_on_vnic=False, availability_domain=None)
        private = ns(id="priv", display_name="private", lifecycle_state="AVAILABLE",
                     prohibit_public_ip_on_vnic=True, availability_domain=None)
        self.oracle.network.list_subnets.return_value = [public, private]
        self.assertEqual(self.oracle.subnet("").id, "pub")
        self.oracle.network.list_subnets.return_value = [private]
        with self.assertRaisesRegex(app.ConfigurationError, "network"):
            self.oracle.subnet("")
        self.oracle.network.list_subnets.return_value = [public, ns(**{**vars(public), "id": "pub2"})]
        with self.assertRaisesRegex(app.ConfigurationError, "--subnet-id"):
            self.oracle.subnet("")


class FreeAllowanceTests(unittest.TestCase):
    def setUp(self):
        self.oracle = app.Oracle.__new__(app.Oracle)
        self.oracle.tenancy = TARGET.compartment
        self.oracle.identity = Mock()
        self.oracle.compute = Mock()
        self.oracle.storage = Mock()
        self.oracle.identity.list_compartments.return_value = [ns(id="child")]
        self.oracle.compute.list_instances.return_value = []
        self.oracle.storage.list_boot_volumes.return_value = []
        self.oracle.storage.list_volumes.return_value = []
        patcher = patch.object(app, "all_items", side_effect=lambda call, **kw: list(call(**kw)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def a1(self, ocpus, memory, name="other"):
        return ns(lifecycle_state="RUNNING", display_name=name, shape=app.SHAPE,
                  shape_config=ns(ocpus=ocpus, memory_in_gbs=memory))

    def test_data_volumes_in_child_compartments_count_toward_free_storage(self):
        self.oracle.storage.list_volumes.side_effect = [[], [ns(lifecycle_state="AVAILABLE", size_in_gbs=101)]]
        with self.assertRaisesRegex(app.ConfigurationError, "exceed the free 200 GB"):
            self.oracle.preflight(TARGET, SETTINGS)

    def test_existing_a1_usage_counts_against_the_allowance(self):
        self.oracle.compute.list_instances.side_effect = [[], [self.a1(1, 6)]]
        with self.assertRaisesRegex(app.ConfigurationError, "exceed the free 2 OCPU"):
            self.oracle.preflight(TARGET, SETTINGS)

    def test_a_second_small_instance_fits_beside_a_first(self):
        self.oracle.compute.list_instances.side_effect = [[self.a1(1, 6)], []]
        self.assertEqual(self.oracle.preflight(TARGET, app.Settings(ocpus=1, memory_gb=6, boot_gb=50)), 0)

    def test_same_name_stops(self):
        self.oracle.compute.list_instances.side_effect = [[ns(
            lifecycle_state="STOPPED", display_name="free-a1", shape="VM.Standard.E2.1.Micro",
            shape_config=None,
        )], []]
        with self.assertRaisesRegex(app.ConfigurationError, "already exists"):
            self.oracle.preflight(TARGET, SETTINGS)

    def test_allow_paid_skips_allowance_checks(self):
        self.oracle.compute.list_instances.side_effect = [[self.a1(2, 12)], []]
        settings = app.Settings(ocpus=4, memory_gb=24, allow_paid=True)
        self.assertEqual(self.oracle.preflight(TARGET, settings), 0)


if __name__ == "__main__":
    unittest.main()
