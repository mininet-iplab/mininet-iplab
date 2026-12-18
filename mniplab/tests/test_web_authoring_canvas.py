"""Unbounded authoring Layouts through authenticated HTTP and exported assets."""

import io
import json
from pathlib import Path
import zipfile
from typing import Any, Dict

import httpx2
import pytest

from mniplab.tests.authoring_fixtures import (
    AuthoringAPIFixture,
    RecordingLauncher,
    host_node,
)
from mniplab.webserver.authoring import shipped_definition


@pytest.mark.unit
class CanvasLayoutAPITests(AuthoringAPIFixture):
    """Save, Preview, publish and download positions anywhere on the canvas."""

    def test_large_layout_survives_preview_publication_and_download(self) -> None:
        """Runtime and downloaded Layouts retain coordinates without rescaling."""
        self._launch_with("multi", RecordingLauncher())

        async def exercise(client: httpx2.AsyncClient) -> None:
            draft = (await client.post("/api/authoring/drafts", json={})).json()
            draft["catalog"]["name"] = "Large canvas"
            draft["catalog"]["area"] = "Static"
            draft["topology"]["nodes"] = [host_node("a", "h1"), host_node("b", "h2")]
            positions = {"a": {"x": -1500.25, "y": -300}, "b": {"x": 4000, "y": 3800.5}}
            draft["layout"]["nodes"] = positions
            url = f"/api/authoring/drafts/{draft['id']}"
            saved = await client.put(url, json={"revision": 0, "document": draft})
            self.assertEqual(saved.status_code, 200, saved.text)
            draft = saved.json()
            self.assertEqual(
                (await client.get(url)).json()["layout"]["nodes"], positions
            )
            preview = await client.post(
                url + "/preview", json={"revision": draft["revision"]}
            )
            self.assertEqual(preview.status_code, 200, preview.text)
            runtime = {"h1": positions["a"], "h2": positions["b"]}
            preview_layout = await client.get(
                "/api/load_layout", params={"example": f"preview-{draft['id']}"}
            )
            self.assertEqual(preview_layout.json()["layout"]["nodes"], runtime)
            published = await client.post(
                url + "/publish", json={"revision": draft["revision"]}
            )
            self.assertEqual(published.status_code, 200, published.text)
            layout = await client.get(
                "/api/load_layout",
                params={"example": published.json()["example"]["id"]},
            )
            self.assertEqual(layout.json()["layout"]["nodes"], runtime)
            download = await client.get(url + "/python.zip")
            self.assertEqual(download.status_code, 200, download.text)
            with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
                filename = next(
                    name for name in archive.namelist() if "/layouts/" in name
                )
                self.assertEqual(json.loads(archive.read(filename))["nodes"], runtime)

        self._as("instructor", exercise)

    def test_invalid_coordinates_are_refused(self) -> None:
        """Only finite numbers can replace a saved Layout's coordinates."""

        async def exercise(client: httpx2.AsyncClient) -> None:
            draft = (await client.post("/api/authoring/drafts", json={})).json()
            draft["topology"]["nodes"] = [host_node("a", "h1")]
            draft["layout"]["nodes"] = {"a": {"x": 2000, "y": 2000}}
            url = f"/api/authoring/drafts/{draft['id']}"
            saved = await client.put(url, json={"revision": 0, "document": draft})
            self.assertEqual(saved.status_code, 200, saved.text)
            draft = saved.json()
            for axis in ("x", "y"):
                invalid: object
                for invalid in (True, None, "2001", [], {}, float("nan"), float("inf"), -float("inf")):
                    with self.subTest(axis=axis, value=invalid):
                        changed = json.loads(json.dumps(draft))
                        changed["layout"]["nodes"]["a"][axis] = invalid
                        response = await client.put(
                            url,
                            content=json.dumps({"revision": draft["revision"], "document": changed}),
                            headers={"Content-Type": "application/json"},
                        )
                        self.assertEqual(response.status_code, 422, response.text)
            self.assertEqual((await client.get(url)).json()["layout"], draft["layout"])

        self._as("instructor", exercise)

    def test_copying_a_shipped_layout_preserves_its_coordinates(self) -> None:
        """Copy keeps negative, large and fractional positions from the running Layout."""
        examples = Path(self.storage.name) / "examples"
        (examples / "definitions").mkdir(parents=True)
        (examples / "layouts").mkdir()
        definition = {
            "schema_version": 3,
            "topology": {"nodes": [host_node("a", "h1"), host_node("b", "h2")], "links": []},
            "address_family": "dual",
            "persistent_config": False,
        }
        positions = {"h1": {"x": -125.5, "y": -500}, "h2": {"x": 4200, "y": 3000.25}}
        (examples / "definitions" / "layout-lab.json").write_text(
            json.dumps(definition), encoding="utf-8")
        (examples / "layouts" / "layout-lab.json").write_text(
            json.dumps({"nodes": positions}), encoding="utf-8")
        (examples / "labs.json").write_text(
            json.dumps([{"id": "layout-lab", "name": "Layout Lab"}]), encoding="utf-8")
        copied = shipped_definition("layout-lab", str(examples))
        self.assertEqual(copied["layout"]["nodes"], {"a": positions["h1"], "b": positions["h2"]})


@pytest.mark.unit
class CanvasSwitchAPITests(AuthoringAPIFixture):
    """A Canvas Switch keeps its spanning-tree options in generated Python."""

    def test_spanning_tree_options_reach_the_generated_script(self) -> None:
        async def exercise(client: httpx2.AsyncClient) -> None:
            draft = (await client.post("/api/authoring/drafts", json={})).json()
            draft["topology"]["nodes"] = [
                {"id": "core", "name": "s1", "type": "switch",
                 "stp": "rstp", "priority": 4096},
            ]
            url = f"/api/authoring/drafts/{draft['id']}"
            saved = await client.put(url, json={"revision": 0, "document": draft})
            self.assertEqual(saved.status_code, 200, saved.text)
            source = (await client.get(url + "/python")).json()["source"]
            self.assertIn("stp='rstp'", source)
            self.assertIn("priority=4096", source)
            self.assertEqual(saved.json()["topology"], draft["topology"])

        self._as("instructor", exercise)

    def test_switch_refuses_unsupported_protocol_or_priority(self) -> None:
        async def exercise(client: httpx2.AsyncClient) -> None:
            draft = (await client.post("/api/authoring/drafts", json={})).json()
            url = f"/api/authoring/drafts/{draft['id']}"
            for options in ({"stp": "mstp"}, {"stp": 1},
                            {"stp": "rstp", "priority": 1},
                            {"stp": True, "priority": -1},
                            {"stp": True, "priority": True},
                            {"priority": 4096}):
                with self.subTest(options=options):
                    draft["topology"]["nodes"] = [
                        {"id": "core", "name": "s1", "type": "switch", **options},
                    ]
                    saved = await client.put(url, json={"revision": 0, "document": draft})
                    self.assertEqual(saved.status_code, 422, saved.text)
                    self.assertEqual(saved.json()["target"]["kind"], "node")
                    self.assertEqual(saved.json()["target"]["id"], "core")

        self._as("instructor", exercise)


def _speaker_node(node_id: str, name: str) -> dict:
    """A Speaker with one neighbour, as the canvas stores one."""
    return {"id": node_id, "name": name, "type": "speaker", "local_as": 65001,
            "routes": [], "startup": [],
            "neighbors": [{"peer": "203.0.113.2", "local_address": "203.0.113.1",
                           "local_as": 65001, "peer_as": 65000, "hold_time": None,
                           "routes": []}]}


@pytest.mark.unit
class CanvasExternalInterfaceAPITests(AuthoringAPIFixture):
    """An External Interface is declared on a Router, Host or Speaker, and validated as a Link end is."""

    def test_a_router_a_host_and_a_speaker_hold_external_interfaces(self) -> None:
        async def exercise(client: httpx2.AsyncClient) -> None:
            draft = await self._router_draft(client)
            url = f"/api/authoring/drafts/{draft['id']}"
            router, host = draft["topology"]["nodes"]
            router["external_interfaces"] = [
                {"interface_id": "if-000000000010", "ipv4": "100.64.0.1/29",
                 "ipv6": "2001:db8:ffff::1/64"},
            ]
            host["external_interfaces"] = [{"interface_id": "if-000000000011"}]
            draft["topology"]["nodes"].append(
                {**_speaker_node("sp", "sp1"), "external_interfaces": [
                    {"interface_id": "if-000000000012", "ipv6": "2001:db8:ffff::3/64",
                     "dhcp6": False}]})
            saved = await client.put(url, json={"revision": draft["revision"], "document": draft})
            self.assertEqual(saved.status_code, 200, saved.text)
            nodes = saved.json()["topology"]["nodes"]
            self.assertEqual([node.get("external_interfaces") for node in nodes], [
                router["external_interfaces"], host["external_interfaces"],
                [{"interface_id": "if-000000000012", "ipv6": "2001:db8:ffff::3/64",
                  "dhcp6": False}]])
            self.assertEqual(saved.json()["schema_version"], 4)

        self._as("instructor", exercise)

    def test_a_switch_an_internet_gateway_a_transit_and_a_container_host_refuse_one(self) -> None:
        refused: Dict[str, Dict[str, Any]] = {
            "s1": {"id": "sw", "name": "s1", "type": "switch"},
            "nat1": {"id": "nat", "name": "nat1", "type": "nat",
                     "subnet": "100.64.0.0/24", "ip": "100.64.0.1"},
            "tr1": {"id": "tr", "name": "tr1", "type": "transit",
                    "subnet": "100.64.1.0/24", "ip": "100.64.1.1", "downstream_ids": ["r"]},
            "c1": {"id": "c", "name": "c1", "type": "container", "image": "alpine:3.20",
                   "ipv4_gateway": "", "ipv6_gateway": "", "startup": []},
        }

        kinds = {"s1": "Switch", "nat1": "Internet Gateway",
                 "tr1": "Transit Internet Gateway", "c1": "Container Host"}

        async def exercise(client: httpx2.AsyncClient) -> None:
            draft = await self._router_draft(client)
            url = f"/api/authoring/drafts/{draft['id']}"
            for name, node in refused.items():
                with self.subTest(name=name):
                    changed = json.loads(json.dumps(draft))
                    changed["topology"]["nodes"].append(
                        {**node, "external_interfaces": [{"interface_id": "if-000000000013"}]})
                    response = await client.put(
                        url, json={"revision": draft["revision"], "document": changed})
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertIn(name, response.json()["detail"])
                    self.assertIn(f"is a {kinds[name]}, which cannot have an External Interface",
                                  response.json()["detail"])

        self._as("instructor", exercise)

    def test_an_external_interface_address_is_validated_as_a_link_ends_are(self) -> None:
        cases = (
            ({"ipv4": "not-an-address"}, "iface-if-000000000014-ipv4"),
            ({"ipv4": "2001:db8::1/64"}, "iface-if-000000000014-ipv4"),
            ({"ipv6": "10.0.0.1/24"}, "iface-if-000000000014-ipv6"),
            ({"ipv4": "100.64.0.1/29", "dhcp4": True}, "iface-if-000000000014-ipv4"),
            ({"dhcp4": True}, "iface-if-000000000014-ipv4"),
            ({"dhcp4": "yes"}, "iface-if-000000000014-ipv4"),
        )

        async def exercise(client: httpx2.AsyncClient) -> None:
            draft = await self._router_draft(client)
            url = f"/api/authoring/drafts/{draft['id']}"
            for fields, control in cases:
                with self.subTest(fields=fields):
                    changed = json.loads(json.dumps(draft))
                    changed["topology"]["nodes"][0]["external_interfaces"] = [
                        {"interface_id": "if-000000000014", **fields}]
                    response = await client.put(
                        url, json={"revision": draft["revision"], "document": changed})
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertEqual(response.json()["target"]["controlId"], control)
                    self.assertEqual(response.json()["target"]["id"], "r")

        self._as("instructor", exercise)

    def test_an_external_interface_identity_is_used_once_across_the_draft(self) -> None:
        async def exercise(client: httpx2.AsyncClient) -> None:
            draft = await self._router_draft(client)
            url = f"/api/authoring/drafts/{draft['id']}"
            draft["topology"]["nodes"][0]["external_interfaces"] = [
                {"interface_id": "if-000000000001"}]
            response = await client.put(
                url, json={"revision": draft["revision"], "document": draft})
            self.assertEqual(response.status_code, 422, response.text)
            self.assertIn("used more than once", response.json()["detail"])

        self._as("instructor", exercise)

    def test_an_unaddressed_external_interface_is_accepted(self) -> None:
        async def exercise(client: httpx2.AsyncClient) -> None:
            draft = await self._router_draft(client)
            url = f"/api/authoring/drafts/{draft['id']}"
            draft["topology"]["nodes"][1]["external_interfaces"] = [
                {"interface_id": "if-000000000015", "ipv4": "", "ipv6": "",
                 "dhcp4": False}]
            response = await client.put(
                url, json={"revision": draft["revision"], "document": draft})
            self.assertEqual(response.status_code, 200, response.text)

        self._as("instructor", exercise)
