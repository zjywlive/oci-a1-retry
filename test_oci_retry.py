from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import oci
import oci_retry as app


TARGET = app.Target("compartment", "test:AP-TOKYO-1-AD-1", "subnet", "image", "test-public-key")


def service_error(status, code, message):
    return oci.exceptions.ServiceError(status, code, {}, message)


class LaunchModelTests(unittest.TestCase):
    def test_reviewed_request_model(self):
        payload = oci.util.to_dict(app.launch_details(TARGET))
        self.assertEqual(payload["shape"], "VM.Standard.A1.Flex")
        self.assertEqual(payload["shape_config"]["ocpus"], 2)
        self.assertEqual(payload["shape_config"]["memory_in_gbs"], 12)
        self.assertEqual(payload["source_details"]["boot_volume_size_in_gbs"], 120)
        self.assertEqual(payload["source_details"]["boot_volume_vpus_per_gb"], 10)
        self.assertTrue(payload["create_vnic_details"]["assign_public_ip"])
        self.assertFalse(payload["create_vnic_details"]["assign_ipv6_ip"])
        self.assertTrue(payload["instance_options"]["are_legacy_imds_endpoints_disabled"])
        self.assertEqual(payload["metadata"]["ssh_authorized_keys"], TARGET.public_key)
        enabled = [
            plugin["name"] for plugin in payload["agent_config"]["plugins_config"]
            if plugin["desired_state"] == "ENABLED"
        ]
        self.assertEqual(enabled, ["Compute Instance Monitoring"])

    def test_capacity_message_is_recognized_separately_from_quota(self):
        self.assertTrue(app.capacity_error(service_error(
            500, "InternalError", "Out of capacity for shape VM.Standard.A1.Flex in availability domain AD-1."
        )))
        self.assertFalse(app.capacity_error(service_error(400, "LimitExceeded", "Shape limit reached.")))


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state.json"
        self.oracle = Mock()
        self.oracle.preflight.return_value = 0
        self.details = app.launch_details(TARGET)

    def test_timeout_reuses_token_and_definitive_capacity_error_allows_fresh_attempt(self):
        self.oracle.compute.launch_instance.side_effect = [
            oci.exceptions.RequestException("Lost response"),
            service_error(500, "InternalError", "Out of host capacity."),
            SimpleNamespace(data=SimpleNamespace(id="accepted-instance")),
        ]
        with patch.object(app.time, "sleep"), patch.object(app, "wait_until_ready") as ready:
            app.run(self.oracle, TARGET, self.details, self.path, 1)
        tokens = [c.kwargs["opc_retry_token"] for c in self.oracle.compute.launch_instance.call_args_list]
        self.assertEqual(len(tokens), 3)
        self.assertEqual(tokens[0], tokens[1])
        self.assertNotEqual(tokens[1], tokens[2])
        ready.assert_called_once_with(self.oracle, TARGET, "accepted-instance")
        state = app.read_state(self.path, app.request_signature(self.details))
        self.assertEqual(state["instance_id"], "accepted-instance")

    def test_accepted_instance_is_checked_instead_of_submitting_again(self):
        app.save_state(self.path, {
            "signature": app.request_signature(self.details),
            "instance_id": "accepted-instance",
        })
        with patch.object(app, "wait_until_ready") as ready:
            app.run(self.oracle, TARGET, self.details, self.path, 1)
        ready.assert_called_once_with(self.oracle, TARGET, "accepted-instance")
        self.oracle.compute.launch_instance.assert_not_called()

    def test_quota_error_stops(self):
        self.oracle.compute.launch_instance.side_effect = service_error(
            400, "LimitExceeded", "No quota remains."
        )
        with patch.object(app.time, "sleep") as sleep:
            with self.assertRaises(oci.exceptions.ServiceError):
                app.run(self.oracle, TARGET, self.details, self.path, 1)
        self.oracle.compute.launch_instance.assert_called_once()
        sleep.assert_not_called()

    def test_expiring_ambiguous_token_stops_without_launching(self):
        app.save_state(self.path, {
            "signature": app.request_signature(self.details),
            "token": "previous-unresolved-token",
            "token_time": 0,
        })
        with self.assertRaises(app.ConfigurationError):
            app.run(self.oracle, TARGET, self.details, self.path, 1)
        self.oracle.compute.launch_instance.assert_not_called()

    def test_guard_refuses_a_different_request_with_the_same_state_file(self):
        app.save_state(self.path, {"signature": "another-request"})
        with self.assertRaises(app.ConfigurationError):
            app.run(self.oracle, TARGET, self.details, self.path, 1)
        self.oracle.compute.launch_instance.assert_not_called()


class FreeAllowanceTests(unittest.TestCase):
    def setUp(self):
        self.oracle = app.Oracle.__new__(app.Oracle)
        self.oracle.tenancy = TARGET.compartment
        self.oracle.identity = Mock()
        self.oracle.compute = Mock()
        self.oracle.storage = Mock()
        self.oracle.identity.list_compartments.return_value = [SimpleNamespace(id="child")]
        self.oracle.compute.list_instances.return_value = []
        self.oracle.storage.list_boot_volumes.return_value = []
        self.oracle.storage.list_volumes.return_value = []

    def test_data_volumes_in_child_compartments_count_toward_free_storage(self):
        self.oracle.storage.list_volumes.side_effect = [[], [
            SimpleNamespace(lifecycle_state="AVAILABLE", size_in_gbs=81)
        ]]
        with patch.object(app, "all_items", side_effect=lambda call, **kw: call(**kw)):
            with self.assertRaisesRegex(app.ConfigurationError, "would exceed 200 GB"):
                self.oracle.preflight(TARGET)

    def test_existing_a1_in_child_compartment_prevents_another_launch(self):
        self.oracle.compute.list_instances.side_effect = [[], [
            SimpleNamespace(lifecycle_state="STOPPED", display_name="other", shape=app.SHAPE)
        ]]
        with patch.object(app, "all_items", side_effect=lambda call, **kw: call(**kw)):
            with self.assertRaisesRegex(app.ConfigurationError, "Existing target or A1"):
                self.oracle.preflight(TARGET)


if __name__ == "__main__":
    unittest.main()
