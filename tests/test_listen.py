import unittest

from server import interface_ipv4, listen_addresses


class ListenTests(unittest.TestCase):
    """A host-networked router bound to loopback also listens on the Docker bridge gateway (notifications#52)."""

    def gateway(self, name):
        return {"docker0": "172.17.0.1"}.get(name)

    def test_default_bind_is_unchanged(self):
        self.assertEqual(listen_addresses({}, self.gateway), ["0.0.0.0"])
        self.assertEqual(listen_addresses({"WIZARD_ROUTER_BIND": "10.0.0.5"}, self.gateway), ["10.0.0.5"])

    def test_loopback_bind_adds_bridge_gateway(self):
        for bind in ("127.0.0.1", "localhost"):
            self.assertEqual(listen_addresses({"WIZARD_ROUTER_BIND": bind}, self.gateway), [bind, "172.17.0.1"])

    def test_no_bridge_or_switched_off_keeps_loopback_only(self):
        self.assertEqual(listen_addresses({"WIZARD_ROUTER_BIND": "127.0.0.1"}, lambda name: None), ["127.0.0.1"])
        self.assertEqual(listen_addresses({"WIZARD_ROUTER_BIND": "127.0.0.1", "WIZARD_ROUTER_BRIDGE_BIND": "off"},
                                          self.gateway), ["127.0.0.1"])

    def test_bridge_interface_can_be_named(self):
        env = {"WIZARD_ROUTER_BIND": "127.0.0.1", "WIZARD_ROUTER_BRIDGE_BIND": "br-tipi"}
        self.assertEqual(listen_addresses(env, lambda name: "172.18.0.1" if name == "br-tipi" else None),
                         ["127.0.0.1", "172.18.0.1"])

    def test_interface_lookup(self):
        self.assertEqual(interface_ipv4("lo"), "127.0.0.1")
        self.assertIsNone(interface_ipv4("no-such-if0"))


if __name__ == "__main__":
    unittest.main()
