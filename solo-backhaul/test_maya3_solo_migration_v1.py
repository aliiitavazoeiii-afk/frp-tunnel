import copy
import unittest
from unittest.mock import patch
import maya3_solo_migration_v1 as m

def config(port=18080):
    return {"inbounds":[{"port":443,"protocol":"vless"}],
            "outbounds":[{"protocol":"socks","tag":"dual-ha-socks","settings":{"servers":[{"address":"127.0.0.1","port":port}]}}],
            "routing":{"rules":[{"network":"TCP","inboundTag":["inbound-443"],"outboundTag":"dual-ha-socks"}]}}
class Maya3Tests(unittest.TestCase):
    def test_only_port_changes(self):
        old=config();new=m.patch(old);expected=copy.deepcopy(old)
        expected["outbounds"][0]["settings"]["servers"][0]["port"]=21001
        self.assertEqual(new,expected)
        self.assertEqual(m.server(old)["port"],18080)
    def test_unknown_port_refused(self):
        with self.assertRaises(RuntimeError):m.patch(config(21101))
    def test_multiple_socks_refused(self):
        x=config();x["outbounds"]*=2
        with self.assertRaises(RuntimeError):m.patch(x)
    def test_wrong_rule_refused(self):
        x=config();x["routing"]["rules"][0]["network"]="udp"
        with self.assertRaises(RuntimeError):m.patch(x)
    def test_external_dependency_refused(self):
        with patch.object(m,"prop",return_value="x-ui.service"):
            with self.assertRaises(RuntimeError):m.safe_disable((m.GW,))
    def test_gateway_only_dependency(self):
        with patch.object(m,"prop",side_effect=lambda u,k:"multi-user.target" if k=="WantedBy" else ""):
            m.safe_disable((m.GW,))
if __name__=="__main__":unittest.main()
