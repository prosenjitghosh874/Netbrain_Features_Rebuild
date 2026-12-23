"""Map layout styles, and saving, opening, attaching and deleting topology maps."""

import json
import unittest

from django.urls import reverse

from nautobot_network_state.models import SavedTopologyMap
from nautobot_network_state.topology.layout import STYLES, layout

from .test_topology import TopologyViewTest


def sample_graph():
    nodes = [{"id": "wan", "name": "WAN", "kind": "circuit", "in_scope": False},
             {"id": "r", "name": "R1", "kind": "router", "in_scope": True},
             {"id": "c", "name": "CORE", "kind": "core", "in_scope": True}]
    links = [{"a": "wan", "b": "r"}, {"a": "r", "b": "c"}]
    for i in range(6):
        nodes.append({"id": f"a{i}", "name": f"ACC{i}", "kind": "access", "in_scope": True})
        links.append({"a": "c", "b": f"a{i}"})
    links.append({"a": "r", "b": "a0"})  # access 0 also links to the router: it should still hang under the core
    return {"nodes": nodes, "links": links}


class LayoutStyleTest(unittest.TestCase):
    def positions(self, style):
        graph = layout(sample_graph(), style=style)
        return {n["name"]: (n["x"], n["y"]) for n in graph["nodes"]}

    def test_every_style_places_every_node_apart(self):
        for style, _ in STYLES:
            spots = self.positions(style)
            self.assertEqual(len(spots), 9, style)
            self.assertEqual(len(set(spots.values())), 9, f"{style}: two devices on the same spot")

    def test_same_data_same_picture(self):
        for style, _ in STYLES:
            self.assertEqual(self.positions(style), self.positions(style), style)

    def test_tree_top_down(self):
        spots = self.positions("tree")
        self.assertLess(spots["WAN"][1], spots["R1"][1])  # circuit above the router
        self.assertLess(spots["R1"][1], spots["CORE"][1])
        self.assertEqual(spots["R1"][0], spots["CORE"][0])  # parent centred over its only child
        self.assertEqual({spots[f"ACC{i}"][1] for i in range(6)}, {spots["CORE"][1] + 140})  # all under the core
        xs = [spots[f"ACC{i}"][0] for i in range(6)]
        self.assertAlmostEqual(spots["CORE"][0], (min(xs) + max(xs)) / 2)

    def test_tree_left_to_right(self):
        spots = self.positions("tree_lr")
        self.assertLess(spots["R1"][0], spots["CORE"][0])
        self.assertLess(spots["CORE"][0], spots["ACC0"][0])
        self.assertEqual(len({spots[f"ACC{i}"][0] for i in range(6)}), 1)

    def test_circular_rings(self):
        spots = self.positions("circular")
        center = spots["R1"]

        def radius(name):
            return ((spots[name][0] - center[0]) ** 2 + (spots[name][1] - center[1]) ** 2) ** 0.5

        self.assertAlmostEqual(radius("CORE"), radius("WAN"), places=0)
        rings = {round(radius(f"ACC{i}")) for i in range(6)}
        self.assertEqual(len(rings), 1)
        self.assertGreater(rings.pop(), radius("CORE"))

    def test_organic_keeps_linked_devices_closer(self):
        spots = self.positions("organic")

        def dist(a, b):
            return ((spots[a][0] - spots[b][0]) ** 2 + (spots[a][1] - spots[b][1]) ** 2) ** 0.5

        self.assertLess(dist("CORE", "ACC3"), dist("WAN", "ACC3"))

    def test_unknown_style_is_layered(self):
        self.assertEqual(self.positions("nope"), self.positions("layered"))


class SavedMapViewTest(TopologyViewTest):
    user_permissions = TopologyViewTest.user_permissions + [
        "nautobot_network_state.view_savedtopologymap", "nautobot_network_state.add_savedtopologymap",
        "nautobot_network_state.change_savedtopologymap", "nautobot_network_state.delete_savedtopologymap"]

    def save(self, **extra):
        data = {"name": "HQ core and access", "description": "for the on-call team", "attach": "on",
                "query": json.dumps({"location": str(self.core.location.pk)}), "style": "tree",
                "positions": json.dumps({str(self.core.pk): [500, 40], "junk": "x"})}
        data.update(extra)
        return self.client.post(reverse("plugins:nautobot_network_state:save_map"), data)

    def test_layout_choice_changes_the_drawing(self):
        tree = self._graph(self.client.get(self.url, {"location": self.core.location.pk, "layout": "tree"}))
        layered = self._graph(self.client.get(self.url, {"location": self.core.location.pk}))
        spot = {n["name"]: (n["x"], n["y"]) for n in tree["nodes"]}
        self.assertNotEqual(spot, {n["name"]: (n["x"], n["y"]) for n in layered["nodes"]})
        response = self.client.get(self.url, {"location": self.core.location.pk, "layout": "tree"})
        self.assertContains(response, '<option value="tree" selected>')

    def test_save_open_and_attach(self):
        response = self.save()
        saved = SavedTopologyMap.objects.get()
        self.assertRedirects(response, saved.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(saved.location, self.core.location)
        self.assertEqual(saved.style, "tree")
        self.assertEqual(saved.positions, {str(self.core.pk): [500, 40]})  # bad values dropped
        self.assertEqual(saved.created_by, self.user.username)

        response = self.client.get(saved.get_absolute_url())
        graph = self._graph(response)
        core = next(n for n in graph["nodes"] if n["id"] == str(self.core.pk))
        self.assertEqual((core["x"], core["y"]), (500, 40))
        self.assertContains(response, "HQ core and access")
        self.assertContains(response, "Attached to")
        self.assertContains(response, "Save changes")
        self.assertContains(response, "were placed by the layout")  # the other devices were not saved

        # The site page lists it.
        self.assertContains(self.client.get(self.core.location.get_absolute_url()), "HQ core and access")
        # Another layout of the saved map ignores the arrangement and says so.
        response = self.client.get(self.url, {"saved": saved.pk, "layout": "circular"})
        self.assertContains(response, "Its saved arrangement is for Tree, top-down")

    def test_update_and_save_as_new(self):
        self.save()
        saved = SavedTopologyMap.objects.get()
        self.save(saved=str(saved.pk), name="Renamed", attach="", positions=json.dumps({}))
        saved.refresh_from_db()
        self.assertEqual(saved.name, "Renamed")
        self.assertIsNone(saved.location)
        self.save(saved=str(saved.pk), as_new="1", name="Copy")
        self.assertEqual(SavedTopologyMap.objects.count(), 2)

    def test_device_map_attaches_to_device_site(self):
        self.save(query=json.dumps({"device": str(self.access.pk), "hops": "2"}))
        saved = SavedTopologyMap.objects.get()
        self.assertEqual(saved.location, self.access.location)
        self.assertEqual(saved.params, {"device": str(self.access.pk), "hops": "2"})

    def test_list_and_delete(self):
        self.save()
        saved = SavedTopologyMap.objects.get()
        response = self.client.get(reverse("plugins:nautobot_network_state:saved_maps"))
        self.assertContains(response, "HQ core and access")
        self.client.post(reverse("plugins:nautobot_network_state:delete_map", kwargs={"pk": saved.pk}))
        self.assertFalse(SavedTopologyMap.objects.exists())

    def test_bad_requests(self):
        response = self.save(query="not json")
        self.assertEqual(SavedTopologyMap.objects.count(), 0)
        response = self.save(query=json.dumps({}))
        self.assertEqual(SavedTopologyMap.objects.count(), 0)
        response = self.client.get(self.url, {"saved": "1234"})
        self.assertRedirects(response, reverse("plugins:nautobot_network_state:saved_maps"),
                             fetch_redirect_response=False)


class SavedMapPermissionTest(TopologyViewTest):
    user_permissions = TopologyViewTest.user_permissions + ["nautobot_network_state.view_savedtopologymap"]

    def test_view_only_user_cannot_save(self):
        self.client.post(reverse("plugins:nautobot_network_state:save_map"), {
            "name": "x", "query": json.dumps({"location": str(self.core.location.pk)}), "style": "tree"})
        self.assertFalse(SavedTopologyMap.objects.exists())
        response = self.client.get(self.url, {"location": self.core.location.pk})
        self.assertNotContains(response, 'data-bs-target="#topo-save"')
