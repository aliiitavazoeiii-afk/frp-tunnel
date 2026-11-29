import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import solo_direct_operator_v2 as op

def config(port=21101):
    return {"outbounds":[{"protocol":"freedom","tag":"direct"},
        {"protocol":"socks","tag":"egress","settings":{"servers":[{"address":"127.0.0.1","port":port}]}}],
        "routing":{"rules":[{"type":"field","inboundTag":["inbound-443"],"network":"TCP","outboundTag":"egress"}]}}

class SoloDirectTest(unittest.TestCase):
    def test_exact_direct_route(self):
        old=config()
        new=copy.deepcopy(old)
        op.socks_server(new)["port"]=21102
        self.assertEqual(op.socks_server(old)["port"],21101)
        self.assertEqual(op.socks_server(new)["port"],21102)
        self.assertEqual(new["routing"],old["routing"])

    def test_gateway_refused(self):
        with self.assertRaises(RuntimeError): op.socks_server(config(18080))

    def test_multiple_socks_refused(self):
        x=config();x["outbounds"].append(copy.deepcopy(x["outbounds"][1]))
        with self.assertRaises(RuntimeError): op.socks_server(x)

    def test_missing_routing_refused(self):
        x=config();x["routing"]["rules"]=[]
        with self.assertRaises(RuntimeError):op.socks_server(x)

    def test_private_bundle(self):
        self.assertEqual(op.bundle_fields("BH_IP='1.2.3.4'\n"),{"BH_IP":"1.2.3.4"})
        for value in ("BH_IP=$(cmd)", "BH_IP='a'\nBH_IP='b'\n"):
            with self.assertRaises(RuntimeError):op.bundle_fields(value)

    def test_single_replacement(self):
        self.assertEqual(op.replace_once("abc","b","x"),"axc")
        for value in ("aaa","bbb"):
            with self.assertRaises(RuntimeError):op.replace_once(value,"a","x")

    def test_failed_candidate_never_stops_xui(self):
        x=config(); raw=json.dumps(x)
        with tempfile.TemporaryDirectory() as d:
            with patch.object(op,"local_preflight",return_value={}),\
                 patch.object(op,"configs",return_value=(raw,x,x,"primary")),\
                 patch.object(op,"confirm"),\
                 patch.object(op,"lane_states",return_value={}),\
                 patch.object(op,"backup_dir",return_value=Path(d)),\
                 patch.object(op,"start_standby",side_effect=RuntimeError("unavailable")),\
                 patch.object(op,"restore_lane") as restore,\
                 patch.object(op,"guard"),\
                 patch.object(op,"run") as command,\
                 patch.object(op,"update_db") as update:
                with self.assertRaises(RuntimeError):op.switch("standby")
                command.assert_not_called();update.assert_not_called();restore.assert_called_once()

if __name__=="__main__":
    unittest.main()
