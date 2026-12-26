"""Tests for what EnhancedJunOSDriver reads out of the Junos interface RPC."""

from unittest.mock import MagicMock

from django.test import SimpleTestCase
from lxml import etree

from netbox_facts.napalm.junos import EnhancedJunOSDriver

INTERFACE_XML = """
<interface-information>
  <physical-interface>
    <name>ge-0/0/0</name>
    <admin-status>up</admin-status>
    <oper-status>up</oper-status>
    <mtu>9192</mtu>
    <speed>{speed}</speed>
    <ethernet-autonegotiation>
      <link-partner-speed>{negotiated}</link-partner-speed>
    </ethernet-autonegotiation>
    <logical-interface>
      <name>ge-0/0/0.0</name>
      <description>uplink</description>
    </logical-interface>
  </physical-interface>
</interface-information>
"""


class JunosInterfaceViewTest(SimpleTestCase):
    """The YAML views feed get_interfaces() every field it parses."""

    def _get_interface(self, speed="Auto", negotiated="1000 Mbps"):
        xml = etree.fromstring(INTERFACE_XML.format(speed=speed, negotiated=negotiated))
        driver = EnhancedJunOSDriver("192.0.2.1", "user", "secret")
        driver.device = MagicMock()
        # PyEZ looks the RPC up by its raw name, which is no Python identifier.
        driver.device.rpc.configure_mock(**{"get-interface-information.return_value": xml})
        return driver.get_interfaces()["ge-0/0/0"]

    def test_auto_speed_falls_back_to_negotiated_speed(self):
        """Regression test for issue #120: a port whose speed reads 'Auto'
        reports the negotiated speed in Mbps instead of -1."""
        for speed, negotiated, expected in (
            ("Auto", "1000 Mbps", 1000.0),
            ("Auto", "10 Gbps", 10000.0),
            ("Auto", "", -1.0),
            ("10Gbps", "", 10000.0),
        ):
            with self.subTest(speed=speed, negotiated=negotiated):
                self.assertEqual(self._get_interface(speed, negotiated)["speed"], expected)

    def test_logical_interface_reports_mtu(self):
        """Regression test for issue #120: a unit carries its port's MTU, so
        an interface created for it does not lack one."""
        self.assertEqual(self._get_interface()["logical_interfaces"]["ge-0/0/0.0"]["mtu"], 9192)
