#!/usr/bin/env python3
"""Offline tests for safe Maya solo operations (no live server access)."""
import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0,str(Path(__file__).resolve().parent))
import ops_inventory_v1 as inv
import manual_standby_v1 as stand
import dual_ops_v1 as dual

HERE=Path(__file__).resolve().parent

class SoloOpsTest(unittest.TestCase):
    def test_syntax_and_no_destructive_cleanup(self):
        for file in ("ops_inventory_v1.py","manual_standby_v1.py","dual_ops_v1.py"):
            code=(HERE/file).read_text(encoding="utf-8")
            ast.parse(code)
        op=(HERE/"ops_inventory_v1.py").read_text()
        self.assertIn('call("apt-get","clean"',op)
        for forbidden in ("rm -rf","apt-get autoremove","sysctl -w",
                          "systemctl restart","iptables -F","docker compose down"):
            self.assertNotIn(forbidden,op)

    def test_known_local_identity(self):
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/"backhaul-bundle.env"
            path.write_text("BH_IRAN_IP='94.184.4.38'\n"
                            "BH_FOREIGN_IP='82.152.132.159'\n"
                            "BH_TOKEN='NEVER_PRINTED'\n",encoding="utf8")
            os.chmod(path,0o600)
            addr=[{"ifname":"ens160","addr_info":[{"family":"inet",
                        "local":"94.184.4.38"}]}]
            fake=subprocess.CompletedProcess([],0,json.dumps(addr),"")
            with mock.patch.object(inv,"BUNDLE",path),mock.patch.object(
                inv.os,"geteuid",return_value=0),mock.patch.object(
                inv,"call",return_value=fake):
                self.assertEqual(inv.identity(),
                                 ("maya1","94.184.4.38","82.152.132.159"))

    def test_wrong_host_ip_refuses_identity(self):
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/"backhaul-bundle.env"
            path.write_text("BH_IRAN_IP='94.184.4.38'\n"
                            "BH_FOREIGN_IP='82.152.132.159'\n")
            os.chmod(path,0o600)
            fake=subprocess.CompletedProcess([],0,json.dumps([
                 {"ifname":"ens160","addr_info":[{"family":"inet",
                    "local":"185.215.230.221"}]}]),"")
            with mock.patch.object(inv,"BUNDLE",path),mock.patch.object(
                inv.os,"geteuid",return_value=0),mock.patch.object(
                inv,"call",return_value=fake):
                with self.assertRaises(inv.Stop):
                    inv.identity()

    def test_optimizer_only_cleans_apt_cache(self):
        calls=[]
        def fake(*argv,**kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv,0,"","")
        services={"x-ui.service":"active","dual-ha-backhaul.service":"active"}
        with mock.patch.object(inv,"identity",return_value=("maya1","94.184.4.38","82.152.132.159")),mock.patch.object(
            inv,"active_snapshot",return_value=services),mock.patch.object(
            inv,"call",side_effect=fake):
            inv.optimizer()
        self.assertEqual(calls,[("apt-get","clean")])

    def test_missing_standby_mapping_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"no-standby.json"
            with mock.patch.object(stand,"CONFIG",p),mock.patch.object(
                stand,"identity",return_value=("maya1","94.184.4.38","82.152.132.159")):
                with self.assertRaises(inv.Stop):
                    stand.conf()

    def test_manifest_rejects_reused_foreign(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"standby.json"
            doc={"format":"SOLO_MANUAL_STANDBY_V1",
                 "iran_ip":"94.184.4.38","node":"maya1",
                 "foreign_standby_instance":"standby_maya1",
                 "foreign_provisioning_ack":"INDEPENDENT_REVERSE_CLIENT_FOR_THIS_IRAN",
                 "primary":{"backend":"backhaul","port":21001,
                            "egress_ip":"82.152.132.159"},
                 "standby":{"backend":"mieru","port":21002,
                            "egress_ip":"82.152.132.159"}}
            p.write_text(json.dumps(doc))
            os.chmod(p,0o600)
            with mock.patch.object(stand,"CONFIG",p),mock.patch.object(
                stand,"identity",return_value=("maya1","94.184.4.38","82.152.132.159")):
                with self.assertRaises(inv.Stop):
                    stand.conf()

    def test_foreign_replacement_refuses_unreviewed_engine(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)
            with mock.patch.object(dual,"LEGACY",p),mock.patch.object(
                dual,"OLD_AUTO",p/"dual_auto.py"),mock.patch.object(
                dual,"OLD_ENGINE",p/"dual.py"),mock.patch.object(
                dual,"OLD_SWAP",p/"dual_swap_v3.py"),mock.patch.object(
                inv,"identity",return_value=("maya1","94.184.4.38","82.152.132.159")):
                with self.assertRaises(inv.Stop):
                    dual.replacement_preflight("8.8.8.8")

if __name__=="__main__":
    unittest.main()
