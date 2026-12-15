"""Typed identifiers from linked sources: what counts as evidence of a machine, and what never does."""

import unittest

import _support  # noqa: F401  (puts src on the path)

from knowitall2.sources import evidence


class EvidenceTests(unittest.TestCase):
    def test_types_have_fixed_strengths(self):
        self.assertEqual("strong", evidence.strength("serial"))
        self.assertEqual("strong", evidence.strength("smbios_uuid"))
        self.assertEqual("native", evidence.strength("instance_uuid"))
        self.assertEqual("mac", evidence.strength("mac"))
        for kind in ("name", "fqdn", "sysname", "ip"):
            self.assertEqual("weak", evidence.strength(kind))
        self.assertIsNone(evidence.item("guid", "x"))   # no type can be invented

    def test_serials_reject_placeholders_and_error_text(self):
        self.assertEqual("SVCTAG1", evidence.serial(" svctag1 "))
        self.assertEqual("FOC0000X1YZ", evidence.serial("FOC0000X1YZ"))
        for bad in ("", None, "0", "To be filled by O.E.M.", "Default string", "00000000", "XXXXXXXX", "n/a",
                    "/bin/cat: /sys/devices/virtual/dmi/id/product_serial: Permission denied",
                    "VMware-42 00 00 00 11 11 22 22-33 33 44 44 55 55 66 66", "abc"):
            with self.subTest(bad=bad):
                self.assertIsNone(evidence.serial(bad))

    def test_a_vmware_serial_spells_the_smbios_uuid(self):
        self.assertEqual("42000000-1111-2222-3333-444455556666",
                         evidence.vmware_serial_uuid("VMware-42 00 00 00 11 11 22 22-33 33 44 44 55 55 66 66"))
        self.assertIsNone(evidence.vmware_serial_uuid("SVCTAG1"))

    def test_uuids_reject_placeholders(self):
        self.assertEqual("42000000-1111-2222-3333-444455556666",
                         evidence.smbios_uuid("{42000000-1111-2222-3333-444455556666}"))
        for bad in ("00000000-0000-0000-0000-000000000000", "FFFFFFFF-FFFF-FFFF-FFFF-FFFFFFFFFFFF",
                    "03000200-0400-0500-0006-000700080009", "not-a-uuid", ""):
            self.assertIsNone(evidence.smbios_uuid(bad))

    def test_only_real_interface_macs_count(self):
        self.assertEqual("00:50:56:00:01:06", evidence.mac("005056000106"))
        self.assertEqual("00:50:56:00:01:06", evidence.mac("00-50-56-00-01-06", interface="ens192",
                                                           interface_type="ethernetCsmacd"))
        for value, interface, kind in (
            ("be:00:00:00:00:01", "", ""),          # locally administered (a Docker bridge's)
            ("02:42:ac:11:00:02", "", ""),          # Docker
            ("01:00:5e:00:00:01", "", ""),          # multicast
            ("ff:ff:ff:ff:ff:ff", "", ""),
            ("00:00:00:00:00:00", "", ""),
            ("00:00:5e:00:01:0a", "", ""),          # VRRP
            ("00:00:0c:07:ac:01", "", ""),          # HSRP
            ("00:50:56:00:01:06", "docker0", ""),
            ("00:50:56:00:01:06", "br-5c1d", ""),
            ("00:50:56:00:01:06", "veth12ab", ""),
            ("00:50:56:00:01:06", "tailscale0", ""),
            ("00:50:56:00:01:06", "eth0", "bridge"),
            ("00:50:56:00:01:06", "lo", "softwareLoopback"),
            ("0050.56a0.01a6.ff", "", ""),
        ):
            with self.subTest(value=value, interface=interface):
                self.assertIsNone(evidence.mac(value, interface=interface, interface_type=kind))

    def test_names_and_addresses(self):
        self.assertEqual("camera-box.example.net", evidence.name("Camera-Box.Example.NET."))
        self.assertIsNone(evidence.name("localhost"))
        self.assertIsNone(evidence.name("192.0.2.38"))        # an address is not a name
        self.assertIsNone(evidence.normalize("fqdn", "camera-box"))
        self.assertEqual("192.0.2.38", evidence.address("192.0.2.38/24"))
        for bad in ("127.0.0.1", "fe80::1", "0.0.0.0", "224.0.0.1", "nope"):
            self.assertIsNone(evidence.address(bad))

    def test_clean_checks_every_item_again_and_keeps_a_stable_order(self):
        items = [{"type": "mac", "value": "005056000106", "with": "192.0.2.38", "part": "ports"},
                 {"type": "mac", "value": "00:50:56:00:01:06", "with": "192.0.2.38/24", "part": "ports"},
                 {"type": "serial", "value": "Default string"}, {"type": "made-up", "value": "x"}, "junk",
                 {"type": "ip", "value": "192.0.2.38"}, {"type": "mac", "value": "00:50:56:00:01:06",
                                                           "with": "127.0.0.1"}]
        self.assertEqual([{"type": "ip", "value": "192.0.2.38"},
                          {"type": "mac", "value": "00:50:56:00:01:06", "with": "192.0.2.38", "part": "ports"}],
                         evidence.clean(items))
        self.assertEqual(evidence.clean(list(reversed(items))), evidence.clean(items))

    def test_a_value_two_records_share_is_no_ones_identity(self):
        records = [{"key": "7", "evidence": [{"type": "serial", "value": "SVCTAG1"}]},     # the iDRAC
                   {"key": "8", "evidence": [{"type": "serial", "value": "SVCTAG1"}]},     # its host
                   {"key": "9", "evidence": [{"type": "serial", "value": "SVCTAG2"}]}]
        self.assertEqual({("serial", "SVCTAG1"): ["7", "8"]}, evidence.unique_per_source(records))


if __name__ == "__main__":
    unittest.main()
