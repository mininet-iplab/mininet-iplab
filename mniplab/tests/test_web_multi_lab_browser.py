"""Browser tests for Multi-Lab Mode: the Group page and the Instructor's dashboard.

Runs on ``mniplab/tests/browser.py``'s ``LiveServerCase``: a real uvicorn
server in Multi-Lab Mode with three accounts, Labs starting as fake
processes, driven by headless Chromium over real HTTP.  What a Learner sees
as their Group, and what the Instructor sees of the class, is what the
tests read off the page.
"""

import itertools
import json
import math
import os
import re
import tempfile
from typing import Any, Set, cast
from unittest.mock import patch
from urllib.parse import urlparse

import pytest

from mniplab.crossconnect.values import CrossConnectName, HostEnd, Vni
from mniplab.net import ExternalInterface
from mniplab.netutils import RoutingQueryService
from mniplab.persistent_config import ConfigCopies
from mniplab.tests.browser import MIN_TARGET_PX, HeldReply, LiveServerCase, Locator, Page, Route, expect
from mniplab.tests.fakes import FakeIntf, fake_root_namespace, use_fresh_cross_connects
from mniplab.tests.test_web_cross_connects import _ExternalLauncher, _running_config
from mniplab.tests.test_web_multi_lab import FakeLauncher
from mniplab.webserver import auth, registry
from mniplab.webserver.config import settings
from mniplab.webserver.groups import Groups
from mniplab.webserver.repositories import GuideRepository
from mniplab.webserver.server_settings import SettingsStore

pytestmark = pytest.mark.browser_classroom


class MultiLabBrowserCase(LiveServerCase):
    """A live server in Multi-Lab Mode, its Labs faked, its Assignments in a temp file."""

    USERS = "learner1:lab12345:learner,learner2:lab54321:learner,instructor1:lab12345:instructor"

    def setUp(self) -> None:
        super().setUp()
        patches = [
            patch.object(settings, "lab_mode", "multi"),
            patch.object(auth.settings, "users", self.USERS),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        previous_groups = registry.groups
        registry.groups = Groups(os.path.join(self.tmp.name, "assignments.json"))
        self.addCleanup(setattr, registry, "groups", previous_groups)
        previous_copies = registry.config_copies
        registry.config_copies = ConfigCopies(
            os.path.join(self.tmp.name, "group-config")
        )
        self.addCleanup(setattr, registry, "config_copies", previous_copies)
        self.launcher = FakeLauncher()
        launcher = patch.object(registry.lab_service, "launcher", self.launcher)
        launcher.start()
        self.addCleanup(launcher.stop)
        registry.lab_service.forget_all()
        self.addCleanup(registry.lab_service.forget_all)

    def select_group(self, page: Page, name: str) -> None:
        """Find and open a Group through the navigation combobox."""
        picker = page.get_by_role("combobox", name="Select Group", exact=True)
        picker.fill(name)
        page.locator("#group-navigation-select-options").get_by_role(
            "option", name=name, exact=True
        ).click()

    def signed_in_as(self, username: str, role: str):
        """A page signed in as a named account, so the Group is that login."""
        from mniplab.webserver.auth import active_sessions, create_session

        assert self.browser is not None
        active_sessions.clear()
        session_id = create_session(username, role)
        context = self.browser.new_context()
        context.add_cookies(
            [{"name": "session", "value": session_id, "url": self.base_url}]
        )
        page = context.new_page()
        page.goto(self.base_url + "/")
        page.wait_for_selector("#app:not(.hidden)")
        self.addCleanup(context.close)
        return page


class GroupPageTests(MultiLabBrowserCase):
    """A Learner's page is their Group's: its Assignment, its Lab, its Terminals."""

    def test_a_group_starts_and_stops_its_own_lab_from_its_assignment(self) -> None:
        registry.groups.assign("learner1", ["ospf-lab"])
        page: Page = self.signed_in_as("learner1", "learner")

        expect(page.locator("#workspace-title")).to_have_text("Labs / learner1")
        expect(page.locator("#group-badge")).to_have_count(0)
        # The account menu names the login in Multi-Lab Mode too.
        expect(page.locator("#account-menu-btn")).to_contain_text("learner1")
        page.wait_for_selector("#start-screen-cards .start-screen-card")
        names = page.locator("#start-screen-cards .catalog-card-name").all_inner_texts()
        self.assertEqual(len(names), 1)
        self.assertIn("OSPF", names[0])

        page.locator("#start-screen-cards .start-screen-start").click()
        page.wait_for_selector("#stop-lab-btn:not([style*='display: none'])")
        self.assertEqual(page.locator("#lab-name").inner_text(), "OSPF Routing Lab")
        # The Lab follows the Group in the breadcrumb and is the current step.
        steps = page.get_by_role("navigation", name="Breadcrumb").get_by_role(
            "listitem"
        )
        self.assertEqual(
            [text for text in steps.all_inner_texts() if text != "/"],
            ["Mininet-IPLab", "Labs / learner1", "OSPF Routing Lab"],
        )
        expect(page.locator("#lab-crumb")).to_have_attribute("aria-current", "page")
        # The Lab Prompt is the Instructor's: a Learner is offered no way in.
        self.assertFalse(page.locator("#lab-prompt-btn").is_visible())
        self.assertEqual(len(self.launcher.children), 1)
        self.assertEqual(registry.lab_service.labs()[0].group, "learner1")

        page.locator("#stop-lab-btn").click()
        page.locator("#confirm-ok").click()
        page.wait_for_selector("#start-screen-cards .start-screen-card")
        self.assertTrue(self.launcher.children[0].stopped)
        self.assertEqual(page.locator("#lab-name").inner_text(), "No lab running")
        # With no Lab the step is gone and the title carries the marker again.
        expect(page.locator("#lab-crumb")).to_be_hidden()
        expect(page.locator("#workspace-title").locator("xpath=..")).to_have_attribute(
            "aria-current", "page"
        )

    def test_the_lab_key_is_in_the_page_url_and_survives_a_reload(self) -> None:
        registry.groups.assign("learner1", ["ospf-lab"])
        page: Page = self.signed_in_as("learner1", "learner")

        # No Lab yet: the URL is the root.
        self.assertEqual(urlparse(page.url).path, "/")

        page.wait_for_selector("#start-screen-cards .start-screen-card")
        page.locator("#start-screen-cards .start-screen-start").click()
        page.wait_for_selector("#stop-lab-btn:not([style*='display: none'])")
        key = self.launcher.children[0].key
        self.assertEqual(urlparse(page.url).path, f"/labs/{key}")

        # A reload lands on the same URL and reconnects to the same Lab.
        page.reload()
        page.wait_for_selector("#stop-lab-btn:not([style*='display: none'])")
        expect(page.locator("#lab-name")).to_have_text("OSPF Routing Lab")
        self.assertEqual(urlparse(page.url).path, f"/labs/{key}")
        self.assertEqual(page.locator("#lab-name").inner_text(), "OSPF Routing Lab")

        # Navigating straight to the Lab's URL in a fresh tab lands on it too.
        fresh = page.context.new_page()
        fresh.goto(f"{self.base_url}/labs/{key}")
        fresh.wait_for_selector("#stop-lab-btn:not([style*='display: none'])")
        expect(fresh.locator("#lab-name")).to_have_text("OSPF Routing Lab")
        self.assertEqual(urlparse(fresh.url).path, f"/labs/{key}")
        self.assertEqual(fresh.locator("#lab-name").inner_text(), "OSPF Routing Lab")
        fresh.close()

        # Stopping returns the URL to the root.
        page.locator("#stop-lab-btn").click()
        page.locator("#confirm-ok").click()
        page.wait_for_selector("#start-screen-cards .start-screen-card")
        self.assertEqual(urlparse(page.url).path, "/")

    def test_the_group_page_says_whether_the_next_start_resumes_or_seeds(self) -> None:
        registry.groups.assign("learner1", ["ospf-lab", "static-lab", "dns-lab"])
        os.makedirs(
            os.path.join(registry.config_copies.copy_dir("learner1", "ospf-lab"), "r1")
        )
        page: Page = self.signed_in_as("learner1", "learner")
        page.wait_for_selector("#start-screen-cards .start-screen-card")

        rows = {
            row.locator(".catalog-card-name").inner_text(): row
            for row in page.locator("#start-screen-cards .start-screen-card").all()
        }
        ospf, static, dns = (
            rows["OSPF Routing Lab"],
            rows["Static Routing Lab"],
            rows["DNS Lab"],
        )
        self.assertEqual(
            ospf.locator(".sidebar-lab-config").inner_text(),
            "Next start resumes your Group's saved Router Configs.",
        )
        self.assertEqual(ospf.locator(".start-screen-start-clean").count(), 1)
        self.assertEqual(
            static.locator(".sidebar-lab-config").inner_text(),
            "Next start begins from the seed.",
        )
        self.assertEqual(static.locator(".start-screen-start-clean").count(), 0)
        self.assertEqual(dns.locator(".sidebar-lab-config").count(), 0)
        self.assertEqual(dns.locator(".start-screen-start-clean").count(), 0)

        # "Start clean" is confirmed, then discards the copy and starts.
        ospf.locator(".start-screen-start-clean").click()
        page.wait_for_selector("#confirm-modal", state="visible")
        message = page.locator("#confirm-modal-message").inner_text()
        # The dialog names what is lost in the note's words, not the mechanism's.
        self.assertIn("your Group's saved Router Configs for OSPF Routing Lab", message)
        self.assertIn("seed", message)
        page.locator("#confirm-ok").click()
        page.wait_for_selector("#stop-lab-btn:not([style*='display: none'])")
        self.assertEqual(self.launcher.children[0].example, "ospf-lab")
        self.assertFalse(registry.config_copies.exists("learner1", "ospf-lab"))


class InstructorDashboardTests(MultiLabBrowserCase):
    """The Instructor sees every Group, edits Assignments, and stops any Lab."""

    def test_dashboard_lists_groups_and_the_assignment_editor_is_a_dialog(self) -> None:
        registry.groups.assign("learner2", ["ospf-lab"])
        page: Page = self.signed_in_as("instructor1", "instructor")

        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        self.assertEqual(
            page.locator("#instructor-dashboard .group-summary").count(), 3
        )
        self.assertEqual(
            page.locator("#instructor-dashboard-cap").inner_text(),
            f"0 of {settings.lab_cap} Labs alive",
        )

        # The Lab can be Running while learner2 has no signed-in Sessions.
        page.get_by_role("button", name="Inspect Group learner2", exact=True).click()
        page.locator("button[data-action='start'][data-group='learner2']").click()
        page.wait_for_selector("button[data-action='stop'][data-group='learner2']")
        self.assertEqual(
            page.locator(
                "article[aria-label='Group learner2'] .activity-dot"
            ).get_attribute("class"),
            "activity-dot activity-dot-active",
        )

        # The Assignment editor is a labelled dialog; focus lands inside; Escape returns it.
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator("button[data-action='assign'][data-group='learner1']").focus()
        page.keyboard.press("Enter")
        page.wait_for_selector("#assignment-modal", state="visible")
        modal = page.locator("#assignment-modal")
        self.assertEqual(modal.get_attribute("role"), "dialog")
        self.assertEqual(
            modal.get_attribute("aria-labelledby"), "assignment-modal-title"
        )
        self.assertEqual(
            page.locator("#assignment-modal-title").inner_text(),
            "Assignment for learner1",
        )
        self.assertTrue(
            page.evaluate(
                "() => document.getElementById('assignment-modal').contains(document.activeElement)"
            )
        )
        page.locator("#assignment-list input[value='static-lab']").check()
        page.locator("#assignment-save").click()
        page.wait_for_selector("#assignment-modal", state="hidden")
        self.assertEqual(registry.groups.assignment("learner1"), ["static-lab"])
        self.assertEqual(
            page.evaluate("() => document.activeElement.dataset.action"), "assign"
        )

        # Stop learner2's Lab from the dashboard.
        page.get_by_role("button", name="Inspect Group learner2", exact=True).click()
        page.locator("button[data-action='stop'][data-group='learner2']").click()
        page.locator("#confirm-ok").click()
        page.wait_for_selector("button[data-action='start'][data-group='learner2']")
        self.assertTrue(self.launcher.children[0].stopped)

    def test_lab_prompt_shortcut_opens_the_groups_terminal_tab(self) -> None:
        registry.groups.assign("learner1", ["ospf-lab"])
        registry.groups.assign("learner2", ["ospf-lab"])
        page: Page = self.signed_in_as("instructor1", "instructor")
        expect(page.locator("#instructor-dashboard")).to_be_visible()
        self.assertEqual(
            page.locator("button[data-action='prompt'][data-group='learner1']").count(),
            0,
        )
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.get_by_role("button", name="Start Lab for learner1", exact=True).click()
        prompt = page.get_by_role(
            "button", name="Open Lab Prompt of learner1", exact=True
        )
        expect(prompt).to_be_visible()
        key1 = self.launcher.children[0].key
        sockets = []
        page.on("websocket", lambda socket: sockets.append(urlparse(socket.url).path))

        # Keyboard activation leaves Overview for the explicitly named Group.
        prompt.focus()
        with page.expect_websocket(
            lambda socket: urlparse(socket.url).path == f"/ws/labs/{key1}/prompt"
        ):
            page.keyboard.press("Enter")
        expect(page.locator("#lab-tab-current")).to_have_text("learner1")
        expect(page.locator("#lab-tab-current")).to_have_attribute(
            "aria-selected", "true"
        )
        page.wait_for_url(self.base_url + f"/labs/{key1}")
        tab = page.locator("#tab-lab-prompt")
        expect(tab).to_have_attribute("aria-selected", "true")
        expect(tab).to_be_focused()
        expect(page.locator("#lab-prompt-modal")).to_have_count(0)
        page.wait_for_function(
            "document.querySelector('#terminal-lab-prompt .xterm-screen') !== null"
        )
        self.assertIn(f"/ws/labs/{key1}/prompt", sockets)

        # The normal header button and Overview shortcut reuse that same tab.
        page.get_by_role("button", name="Open Lab Prompt", exact=True).click()
        expect(page.locator("#tab-lab-prompt")).to_have_count(1)
        page.get_by_role("tab", name="Overview", exact=True).click()
        prompt.click()
        expect(page.locator("#tab-lab-prompt")).to_have_attribute(
            "aria-selected", "true"
        )
        expect(page.locator("#tab-lab-prompt")).to_have_count(1)
        self.assertEqual(sockets.count(f"/ws/labs/{key1}/prompt"), 1)

        # Switching to another Group must bind before opening its prompt.
        page.get_by_role("tab", name="Overview", exact=True).click()
        page.get_by_role("button", name="Inspect Group learner2", exact=True).click()
        page.get_by_role("button", name="Start Lab for learner2", exact=True).click()
        expect(
            page.get_by_role("button", name="Open Lab Prompt of learner2", exact=True)
        ).to_be_visible()
        key2 = next(
            lab.key for lab in registry.lab_service.labs() if lab.group == "learner2"
        )
        with page.expect_websocket(
            lambda socket: urlparse(socket.url).path == f"/ws/labs/{key2}/prompt"
        ):
            page.get_by_role(
                "button", name="Open Lab Prompt of learner2", exact=True
            ).click()
        page.wait_for_url(self.base_url + f"/labs/{key2}")
        expect(page.locator("#lab-tab-current")).to_have_text("learner2")
        expect(page.locator("#tab-lab-prompt")).to_have_attribute(
            "aria-selected", "true"
        )
        page.wait_for_function(
            "document.querySelector('#terminal-lab-prompt .xterm-screen') !== null"
        )
        self.assertIn(f"/ws/labs/{key2}/prompt", sockets)
        self.assertEqual(len(self.launcher.children), 2)

    def test_a_delayed_prompt_shortcut_does_not_override_later_navigation(self) -> None:
        registry.groups.assign("learner1", ["ospf-lab"])
        page: Page = self.signed_in_as("instructor1", "instructor")
        result = page.request.post(
            self.base_url + "/api/labs",
            data={"group": "learner1", "example_id": "ospf-lab"},
        )
        self.assertTrue(result.ok)
        key = result.json()["key"]
        page.reload()
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        held = []
        page.route(f"**/api/labs/{key}", lambda route: held.append(route))
        page.get_by_role("button", name="Open Lab Prompt of learner1", exact=True).click()
        expect(page.locator("#lab-tab-current")).to_have_attribute(
            "aria-selected", "true"
        )
        page.get_by_role("tab", name="Overview", exact=True).click()
        self.assertEqual(len(held), 1)
        held[0].fulfill(
            json={"key": key, "example": "ospf-lab", "running": True, "nodes": 2}
        )
        page.wait_for_function(
            "url => performance.getEntriesByName(url).length > 0",
            arg=self.base_url + f"/api/labs/{key}",
        )
        page.unroute(f"**/api/labs/{key}")
        expect(page.locator("#lab-tab-overview")).to_have_attribute(
            "aria-selected", "true"
        )
        expect(page.locator("#tab-lab-prompt")).to_have_count(0)
        self.assertEqual(urlparse(page.url).path, "/")

    def test_a_prompt_shortcut_for_a_stopped_lab_opens_no_prompt(self) -> None:
        registry.groups.assign("learner1", ["ospf-lab"])
        page: Page = self.signed_in_as("instructor1", "instructor")
        result = page.request.post(
            self.base_url + "/api/labs",
            data={"group": "learner1", "example_id": "ospf-lab"},
        )
        self.assertTrue(result.ok)
        key = result.json()["key"]
        page.reload()
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        expect(
            page.get_by_role("button", name="Open Lab Prompt of learner1", exact=True)
        ).to_be_visible()
        self.assertTrue(page.request.post(self.base_url + f"/api/labs/{key}/stop").ok)
        page.get_by_role("button", name="Open Lab Prompt of learner1", exact=True).click()
        expect(page.locator("#lab-prompt-modal")).to_have_count(0)
        expect(page.locator("#tab-lab-prompt")).to_have_count(0)
        expect(page.locator("#lab-prompt-btn")).to_be_hidden()

    def test_a_reset_from_the_dialog_discards_only_that_groups_copy(self) -> None:
        """The named row resets that Group alone, and says so when it is done."""
        registry.groups.assign("learner1", ["ospf-lab"])
        registry.groups.assign("learner2", ["ospf-lab"])
        for group in ("learner1", "learner2"):
            os.makedirs(
                os.path.join(registry.config_copies.copy_dir(group, "ospf-lab"), "r1")
            )
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator(
            "button[data-action='reset-config'][data-group='learner1']"
        ).click()
        page.wait_for_selector("#config-reset-modal", state="visible")

        row = page.locator(
            "#config-reset-modal button[data-action='reset'][data-example='ospf-lab']"
        )
        self.assertEqual(row.inner_text(), "Reset ospf-lab")
        self.assertEqual(
            row.get_attribute("aria-label"), "Reset ospf-lab for learner1"
        )
        row.click()
        page.wait_for_selector("#confirm-modal", state="visible")
        page.locator("#confirm-ok").click()

        page.wait_for_function(
            "() => document.getElementById('instructor-dashboard-status')"
            ".textContent.includes('reset to the seed')"
        )
        self.assertFalse(registry.config_copies.exists("learner1", "ospf-lab"))
        self.assertTrue(registry.config_copies.exists("learner2", "ospf-lab"))

    def test_a_group_card_carries_one_reset_control_however_many_copies(self) -> None:
        """One ``Reset Config…`` per card, never one button per Config Copy.

        A Group that has worked through four assigned Lab Examples holds
        four Config Copies.  Rendering a reset per Copy puts four controls
        side by side that read alike, so the Instructor picks between them
        by guessing and a wrong guess discards another Lab's saved work.
        """
        examples = ["ospf-lab", "bgp-lab", "static-lab", "bgp-path-lab"]
        registry.groups.assign("learner1", examples)
        for example in examples:
            os.makedirs(
                os.path.join(registry.config_copies.copy_dir("learner1", example), "r1")
            )
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")

        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        card = page.locator("article[aria-label='Group learner1']")
        opener = card.locator("button[data-action='reset-config']")
        self.assertEqual(opener.count(), 1)
        self.assertEqual(opener.inner_text(), "Reset Router Config…")
        # The Copies are reached through the dialog, never from the card.
        self.assertEqual(card.locator("button[data-action='reset']").count(), 0)

    def test_the_group_reset_dialog_names_each_lab_example_in_view(self) -> None:
        """Each row names its Lab Example in visible text, not only in aria."""
        examples = ["ospf-lab", "bgp-lab"]
        registry.groups.assign("learner1", examples)
        for example in examples:
            os.makedirs(
                os.path.join(registry.config_copies.copy_dir("learner1", example), "r1")
            )
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator(
            "button[data-action='reset-config'][data-group='learner1']"
        ).click()
        page.wait_for_selector("#config-reset-modal", state="visible")

        rows = page.locator("#config-reset-modal button[data-action='reset']")
        self.assertEqual(rows.count(), 2)
        self.assertEqual(
            sorted(rows.nth(i).inner_text() for i in range(rows.count())),
            ["Reset bgp-lab", "Reset ospf-lab"],
        )

    def test_a_row_whose_lab_is_alive_is_disabled_with_its_reason(self) -> None:
        """A reset that must fail is refused up front, not after a confirm.

        The Lab on that Lab Example holds the Config Copy open, so the
        server refuses the reset.  Offering the row, taking a confirmation
        for an irreversible act and only then reporting the refusal makes
        the confirmation theatre.
        """
        registry.groups.assign("learner1", ["ospf-lab"])
        os.makedirs(
            os.path.join(registry.config_copies.copy_dir("learner1", "ospf-lab"), "r1")
        )
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator("button[data-action='start'][data-group='learner1']").click()
        page.wait_for_selector("button[data-action='stop'][data-group='learner1']")

        page.locator(
            "button[data-action='reset-config'][data-group='learner1']"
        ).click()
        page.wait_for_selector("#config-reset-modal", state="visible")

        row = page.locator(
            "#config-reset-modal button[data-action='reset'][data-example='ospf-lab']"
        )
        self.assertTrue(row.is_disabled())
        self.assertIn(
            "stop it first",
            page.locator("#config-reset-modal .config-reset-reason").inner_text(),
        )

    def test_the_reset_rows_read_as_destructive_and_carry_no_markers(self) -> None:
        """A row that discards saved work never looks like a benign control.

        The rows sit in a list, so the default markers would render beside
        them; and a reset that renders like Assign… gives the Instructor no
        signal that this one cannot be undone.
        """
        registry.groups.assign("learner1", ["ospf-lab"])
        os.makedirs(
            os.path.join(registry.config_copies.copy_dir("learner1", "ospf-lab"), "r1")
        )
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator(
            "button[data-action='reset-config'][data-group='learner1']"
        ).click()
        page.wait_for_selector("#config-reset-modal", state="visible")

        markers = page.locator("#config-reset-list").evaluate(
            "el => getComputedStyle(el).listStyleType"
        )
        self.assertEqual(markers, "none")

        row_colour = page.locator(
            "#config-reset-modal button[data-action='reset']"
        ).first.evaluate("el => getComputedStyle(el).color")
        benign_colour = page.locator(
            "button[data-action='assign'][data-group='learner1']"
        ).evaluate("el => getComputedStyle(el).color")
        self.assertNotEqual(row_colour, benign_colour)

    def test_a_reset_row_leaves_the_open_dialog_once_its_copy_is_gone(self) -> None:
        """The dialog reflects the reset without being closed and reopened.

        A row still offering a Config Copy that no longer exists invites a
        second reset of nothing, and tells the Instructor the first one did
        not work.
        """
        examples = ["ospf-lab", "bgp-lab"]
        registry.groups.assign("learner1", examples)
        for example in examples:
            os.makedirs(
                os.path.join(registry.config_copies.copy_dir("learner1", example), "r1")
            )
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator(
            "button[data-action='reset-config'][data-group='learner1']"
        ).click()
        page.wait_for_selector("#config-reset-modal", state="visible")

        page.locator(
            "#config-reset-modal button[data-action='reset'][data-example='ospf-lab']"
        ).click()
        page.wait_for_selector("#confirm-modal", state="visible")
        page.locator("#confirm-ok").click()
        # The status is announced before the refresh that re-renders the
        # dialog, so wait on the list rather than racing it.
        page.wait_for_function(
            "() => document.querySelectorAll("
            "'#config-reset-modal button[data-action=\\'reset\\']').length === 1"
        )

        # Still open, and now showing only the Copy that survives.
        rows = page.locator("#config-reset-modal button[data-action='reset']")
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first.inner_text(), "Reset bgp-lab")

    def test_the_class_wide_dialog_lists_only_examples_a_copy_exists_of(self) -> None:
        """Driven by the Config Copies that exist, not the catalogue's flag.

        ``bgp-lab`` declares Persistent Config but no Group has started it,
        so there is nothing to reset and it has no row.  Listing every
        Lab Example that *could* hold a Copy is what put eleven identical
        controls on the old Catalog.
        """
        registry.groups.assign("learner1", ["ospf-lab", "bgp-lab"])
        registry.groups.assign("learner2", ["ospf-lab"])
        for group in ("learner1", "learner2"):
            os.makedirs(
                os.path.join(registry.config_copies.copy_dir(group, "ospf-lab"), "r1")
            )
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")

        page.locator("#overview-config-reset").click()
        page.wait_for_selector("#config-reset-modal", state="visible")

        rows = page.locator("#config-reset-modal button[data-action='reset-all']")
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first.inner_text(), "Reset ospf-lab")
        self.assertEqual(
            page.locator(
                "#config-reset-modal button[data-example='bgp-lab']"
            ).count(),
            0,
        )

    def test_a_class_wide_reset_discards_every_groups_copy(self) -> None:
        """One row, every Group's Copy of that Lab Example, in one act."""
        registry.groups.assign("learner1", ["ospf-lab"])
        registry.groups.assign("learner2", ["ospf-lab"])
        for group in ("learner1", "learner2"):
            os.makedirs(
                os.path.join(registry.config_copies.copy_dir(group, "ospf-lab"), "r1")
            )
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.locator("#overview-config-reset").click()
        page.wait_for_selector("#config-reset-modal", state="visible")

        page.locator(
            "#config-reset-modal button[data-action='reset-all'][data-example='ospf-lab']"
        ).click()
        page.wait_for_selector("#confirm-modal", state="visible")
        page.locator("#confirm-ok").click()
        page.wait_for_function(
            "() => document.getElementById('instructor-dashboard-status')"
            ".textContent.includes('seed')"
        )

        self.assertFalse(registry.config_copies.exists("learner1", "ospf-lab"))
        self.assertFalse(registry.config_copies.exists("learner2", "ospf-lab"))

    def test_a_class_wide_row_is_blocked_by_any_one_live_lab(self) -> None:
        """One Group's Lab blocks the whole row, and the row says whose.

        A class-wide reset is all or nothing: the server refuses it, with
        nothing reset, while any named Group's Lab on that Lab Example is
        alive.  So the Instructor cannot reset the other Groups by pressing
        on, and a row that stayed enabled would take a confirmation for an
        act that cannot happen.  Naming the Group is what makes the refusal
        actionable — there is nothing on the row to tell the Instructor
        which of the Groups to go and stop.
        """
        registry.groups.assign("learner1", ["ospf-lab"])
        registry.groups.assign("learner2", ["ospf-lab"])
        for group in ("learner1", "learner2"):
            os.makedirs(
                os.path.join(registry.config_copies.copy_dir(group, "ospf-lab"), "r1")
            )
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner2", exact=True).click()
        page.locator("button[data-action='start'][data-group='learner2']").click()
        page.wait_for_selector("button[data-action='stop'][data-group='learner2']")

        page.locator("#overview-config-reset").click()
        page.wait_for_selector("#config-reset-modal", state="visible")

        row = page.locator(
            "#config-reset-modal button[data-action='reset-all'][data-example='ospf-lab']"
        )
        self.assertTrue(row.is_disabled())
        reason = page.locator("#config-reset-modal .config-reset-reason").inner_text()
        self.assertIn("learner2", reason)
        self.assertIn("stop it first", reason)

    def test_a_class_wide_row_names_every_group_holding_it_open(self) -> None:
        """Two live Labs, both named, and the sentence agrees with them.

        Naming only the first would send the Instructor back for a second
        refusal, so every Group holding the row open is listed.
        """
        registry.groups.assign("learner1", ["ospf-lab"])
        registry.groups.assign("learner2", ["ospf-lab"])
        for group in ("learner1", "learner2"):
            os.makedirs(
                os.path.join(registry.config_copies.copy_dir(group, "ospf-lab"), "r1")
            )
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        for group in ("learner1", "learner2"):
            page.get_by_role("button", name=f"Inspect Group {group}", exact=True).click()
            page.locator(f"button[data-action='start'][data-group='{group}']").click()
            page.wait_for_selector(f"button[data-action='stop'][data-group='{group}']")

        page.locator("#overview-config-reset").click()
        page.wait_for_selector("#config-reset-modal", state="visible")

        reason = page.locator("#config-reset-modal .config-reset-reason").inner_text()
        self.assertIn("learner1", reason)
        self.assertIn("learner2", reason)
        self.assertIn("run this Lab", reason)
        self.assertIn("stop them first", reason)

    def test_the_class_wide_dialog_drops_a_row_once_no_copy_remains(self) -> None:
        """The class dialog refreshes like the per-Group one, not on reopen."""
        registry.groups.assign("learner1", ["ospf-lab", "bgp-lab"])
        registry.groups.assign("learner2", ["ospf-lab"])
        os.makedirs(
            os.path.join(registry.config_copies.copy_dir("learner1", "bgp-lab"), "r1")
        )
        for group in ("learner1", "learner2"):
            os.makedirs(
                os.path.join(registry.config_copies.copy_dir(group, "ospf-lab"), "r1")
            )
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.locator("#overview-config-reset").click()
        page.wait_for_selector("#config-reset-modal", state="visible")
        self.assertEqual(
            page.locator("#config-reset-modal button[data-action='reset-all']").count(), 2
        )

        page.locator(
            "#config-reset-modal button[data-action='reset-all'][data-example='ospf-lab']"
        ).click()
        page.wait_for_selector("#confirm-modal", state="visible")
        page.locator("#confirm-ok").click()
        page.wait_for_function(
            "() => document.querySelectorAll("
            "'#config-reset-modal button[data-action=\\'reset-all\\']').length === 1"
        )

        rows = page.locator("#config-reset-modal button[data-action='reset-all']")
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first.inner_text(), "Reset bgp-lab")

    def test_the_dialog_reports_its_own_reset(self) -> None:
        """What happened is readable without closing the dialog.

        The dashboard's status line sits behind the overlay, so a reset
        driven from the dialog would otherwise report into a region the
        Instructor cannot see.
        """
        examples = ["ospf-lab", "bgp-lab"]
        registry.groups.assign("learner1", examples)
        for example in examples:
            os.makedirs(
                os.path.join(registry.config_copies.copy_dir("learner1", example), "r1")
            )
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator(
            "button[data-action='reset-config'][data-group='learner1']"
        ).click()
        page.wait_for_selector("#config-reset-modal", state="visible")
        page.locator(
            "#config-reset-modal button[data-action='reset'][data-example='ospf-lab']"
        ).click()
        page.wait_for_selector("#confirm-modal", state="visible")
        page.locator("#confirm-ok").click()

        page.wait_for_function(
            "() => document.getElementById('config-reset-status')"
            ".textContent.includes('ospf-lab')"
        )
        self.assertIn(
            "seed", page.locator("#config-reset-status").inner_text()
        )

    def test_the_class_wide_opener_names_its_scope_on_its_face(self) -> None:
        """The header's opener never reads the same as a card's.

        Both open the same dialog at different scopes.  Sharing a label
        leaves the scope readable only after the dialog is open, which is
        the confusion the naming rule exists to prevent.
        """
        registry.groups.assign("learner1", ["ospf-lab"])
        os.makedirs(
            os.path.join(registry.config_copies.copy_dir("learner1", "ospf-lab"), "r1")
        )
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")

        header = page.locator("#overview-config-reset")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        card = page.locator(
            "button[data-action='reset-config'][data-group='learner1']"
        )
        self.assertEqual(header.inner_text(), "Reset every Group's Router Config…")
        self.assertNotEqual(header.inner_text(), card.inner_text())

    def test_the_reset_dialog_leaves_the_dashboard_legible_behind_it(self) -> None:
        """No blur behind this dialog: the class state is the context for it.

        A reset changes the cards behind — a Group loses its opener when its
        last Config Copy goes — and the Instructor should be able to read
        that happening rather than watch a blurred rectangle.
        """
        registry.groups.assign("learner1", ["ospf-lab"])
        os.makedirs(
            os.path.join(registry.config_copies.copy_dir("learner1", "ospf-lab"), "r1")
        )
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator(
            "button[data-action='reset-config'][data-group='learner1']"
        ).click()
        page.wait_for_selector("#config-reset-modal", state="visible")

        blur = page.locator("#config-reset-modal").evaluate(
            "el => getComputedStyle(el).backdropFilter"
        )
        self.assertEqual(blur, "none")

    def test_the_assignment_editor_carries_the_facts_and_the_guide(self) -> None:
        """The one listing shows what the Catalog used to: facts and a Guide.

        With no Catalog surface this is where an Instructor compares Lab
        Examples, so the protocols, node count and Guide belong on the row
        being chosen rather than on a listing somewhere else.
        """
        registry.groups.assign("learner1", [])
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator("button[data-action='assign'][data-group='learner1']").click()
        page.wait_for_selector("#assignment-modal", state="visible")

        row = page.locator("#assignment-list li", has_text="OSPF Routing Lab")
        meta = row.locator(".assignment-example-meta")
        self.assertIn("OSPF", meta.inner_text())
        self.assertIn("18 nodes", meta.inner_text())
        # The name and the facts must not run together into "LabBGP".
        self.assertEqual(
            meta.evaluate("el => getComputedStyle(el).display"), "block"
        )

        # The Guide control rides on a row that ships one, addressed by its
        # Lab Example id since several names share a prefix.
        guide = page.locator(
            "#assignment-list button[data-action='guide'][data-example='static-lab']"
        )
        # Secondary to the Lab Example's name, not louder than it.
        guide_size = guide.evaluate("el => parseFloat(getComputedStyle(el).fontSize)")
        body_size = row.evaluate("el => parseFloat(getComputedStyle(el).fontSize)")
        self.assertLess(guide_size, body_size)

    def test_the_running_example_chip_opens_that_examples_guide(self) -> None:
        """A Lab Example with a Guide links to its actual readable content.

        With no Catalog to scroll to, the name on the card is the closest
        thing to hand when the Instructor wants to know what a Group is
        working on.
        """
        registry.groups.assign("learner1", ["static-lab"])
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator("button[data-action='start'][data-group='learner1']").click()
        page.wait_for_selector("button[data-action='stop'][data-group='learner1']")

        chip = page.locator(
            "article[aria-label='Group learner1'] a.group-card-lab"
        )
        self.assertEqual(chip.inner_text(), "Static Routing Lab")
        href = chip.get_attribute("href")
        assert href is not None
        self.assertIn("/guide?example=static-lab", href)
        self.assertEqual(chip.get_attribute("target"), "_blank")
        with page.expect_popup() as opened:
            chip.click()
        guide = opened.value
        expect(guide.locator("#guide-content")).to_contain_text("What you will learn")
        guide.close()

    def test_no_catalog_surface_remains(self) -> None:
        """One listing of Lab Examples for the Instructor: the Assignment editor.

        A second listing duplicated the surface the Instructor already
        chooses from, and carried a column of reset controls that named
        nothing.
        """
        registry.groups.assign("learner1", ["ospf-lab"])
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")

        self.assertEqual(page.locator("#instructor-dashboard-browse").count(), 0)
        self.assertEqual(page.locator("#catalog-modal").count(), 0)
        self.assertEqual(page.locator("#overview-subtab-catalog").count(), 0)
        self.assertEqual(page.locator("#overview-catalog-list").count(), 0)

    def test_the_assignment_editor_filters_as_the_instructor_types(self) -> None:
        """Search narrows the one listing, and never hides a ticked choice.

        This is the only listing of Lab Examples and it grows with the
        catalogue, so assigning one means scrolling past every other.  A
        filter that hid an already-ticked row would hide a decision the
        Instructor cannot see they have made.
        """
        registry.groups.assign("learner1", ["ospf-lab"])
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator("button[data-action='assign'][data-group='learner1']").click()
        page.wait_for_selector("#assignment-modal", state="visible")

        rows = page.locator("#assignment-list li")
        everything = rows.count()
        self.assertGreater(everything, 5)

        page.locator("#assignment-search").fill("path selection")
        page.wait_for_function(
            "() => [...document.querySelectorAll('#assignment-list li')]"
            ".filter(li => li.offsetParent !== null).length === 2"
        )
        shown = [
            rows.nth(i).inner_text()
            for i in range(rows.count())
            if rows.nth(i).is_visible()
        ]
        # The match, and the ticked ospf-lab which the filter must not hide.
        self.assertTrue(any("Path Selection" in row for row in shown), shown)
        self.assertTrue(any("OSPF Routing Lab" in row for row in shown), shown)

        page.locator("#assignment-search").fill("")
        page.wait_for_function(
            "() => [...document.querySelectorAll('#assignment-list li')]"
            f".filter(li => li.offsetParent !== null).length === {everything}"
        )

    def test_open_guide_renders_beside_the_list(self) -> None:
        """The Guide reads in the editor, not in a window away from it.

        The Instructor is choosing between Lab Examples; sending them to
        another tab to read one costs the comparison they were making.
        """
        registry.groups.assign("learner1", [])
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator("button[data-action='assign'][data-group='learner1']").click()
        page.wait_for_selector("#assignment-modal", state="visible")

        page.locator(
            "#assignment-list button[data-action='guide'][data-example='static-lab']"
        ).click()
        page.wait_for_selector("#assignment-guide-body h1, #assignment-guide-body h2")

        pane = page.locator("#assignment-guide")
        self.assertTrue(pane.is_visible())
        # The Guide is the thing being read, so it is not the narrower half.
        pane_box = pane.bounding_box()
        chooser_box = page.locator("#assignment-modal .assignment-fieldset").bounding_box()
        assert pane_box is not None and chooser_box is not None
        self.assertGreaterEqual(pane_box["width"], chooser_box["width"])
        self.assertIn(
            "static-lab", page.locator("#assignment-guide-title").inner_text()
        )
        # Rendered markdown, not the raw source.
        self.assertGreater(page.locator("#assignment-guide-body p").count(), 0)

    def test_open_guide_appears_only_where_a_guide_exists(self) -> None:
        """No control that leads nowhere.

        An Example without a guide must not offer Open Guide: that
        promises teaching material that is not there.
        """
        registry.groups.assign("learner1", [])
        shipped = GuideRepository.available

        def without_ospf_guide(example, *args, **kwargs):
            # Every shipped Example has a Guide now; pretend one has none.
            return False if example == "ospf-lab" else shipped(example, *args, **kwargs)

        patcher = patch.object(GuideRepository, "available", side_effect=without_ospf_guide)
        patcher.start()
        self.addCleanup(patcher.stop)
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator("button[data-action='assign'][data-group='learner1']").click()
        page.wait_for_selector("#assignment-modal", state="visible")

        # static-lab ships examples/guides/static-lab.md; ospf-lab is made to have none.
        self.assertEqual(
            page.locator(
                "#assignment-list button[data-action='guide'][data-example='static-lab']"
            ).count(),
            1,
        )
        self.assertEqual(
            page.locator(
                "#assignment-list button[data-action='guide'][data-example='ospf-lab']"
            ).count(),
            0,
        )

    def test_the_guide_pane_closes_and_hands_focus_back(self) -> None:
        """The pane can be dismissed without closing the whole editor.

        Reading a Guide is a detour inside choosing; leaving it open is not
        the only way back, and the keyboard must return to where it left.
        """
        registry.groups.assign("learner1", [])
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator("button[data-action='assign'][data-group='learner1']").click()
        page.wait_for_selector("#assignment-modal", state="visible")

        opener = page.locator(
            "#assignment-list button[data-action='guide'][data-example='static-lab']"
        )
        opener.click()
        page.wait_for_selector("#assignment-guide-body h1, #assignment-guide-body h2")
        wide = page.locator("#assignment-modal .modal-content").bounding_box()

        page.locator("#assignment-guide-close").click()
        page.wait_for_selector("#assignment-guide", state="hidden")

        # The chooser has the modal to itself again.
        narrow = page.locator("#assignment-modal .modal-content").bounding_box()
        assert wide is not None and narrow is not None
        self.assertLess(narrow["width"], wide["width"])
        # Focus returns to the control that opened the pane.
        self.assertEqual(
            page.evaluate("() => document.activeElement.dataset.example"), "static-lab"
        )

    def test_group_cards_show_lab_status_independent_of_presence(self) -> None:
        """A Lab's status stays clear even when its Group has no Sessions."""
        registry.groups.assign("learner1", ["ospf-lab"])
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")

        expect(page.locator(".group-summary")).to_have_count(3)
        page.get_by_role("button", name="Inspect Group instructor1", exact=True).click()

        # Both signed-in and absent Groups have stopped Labs initially.
        instructor = page.locator("#instructor-dashboard .group-card")
        self.assertEqual(
            instructor.locator(".activity-dot").get_attribute("class"),
            "activity-dot activity-dot-stopped",
        )
        self.assertEqual(
            instructor.locator(".activity-dot").get_attribute("aria-label"),
            "Lab stopped",
        )
        self.assertEqual(
            instructor.locator(".group-card-summary").inner_text(), "stopped"
        )
        for learner in ("learner1", "learner2"):
            page.get_by_role(
                "button", name=f"Inspect Group {learner}", exact=True
            ).click()
            self.assertEqual(
                page.locator("#instructor-dashboard .group-card")
                .locator(".activity-dot")
                .get_attribute("class"),
                "activity-dot activity-dot-stopped",
            )
            self.assertEqual(
                page.locator("#instructor-dashboard .group-card")
                .locator(".group-card-summary")
                .inner_text(),
                "stopped",
            )

        # Starting a Lab shows Running while presence remains No sessions.
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator("button[data-action='start'][data-group='learner1']").click()
        page.wait_for_selector("button[data-action='stop'][data-group='learner1']")
        card = page.locator("article[aria-label='Group learner1']")
        self.assertEqual(
            card.locator(".activity-dot").get_attribute("class"),
            "activity-dot activity-dot-active",
        )
        self.assertRegex(
            card.locator(".group-card-summary").inner_text(), r" · \d+ terminals?$"
        )

    def test_legacy_idle_activity_does_not_change_the_lab_status(self) -> None:
        """Legacy connection activity does not masquerade as learner input."""
        threshold = patch.object(settings, "activity_idle_threshold", -1)
        threshold.start()
        self.addCleanup(threshold.stop)
        registry.groups.assign("instructor1", ["ospf-lab"])
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group instructor1", exact=True).click()
        page.locator("button[data-action='start'][data-group='instructor1']").click()
        page.wait_for_selector("button[data-action='stop'][data-group='instructor1']")

        card = page.locator("article[aria-label='Group instructor1']")
        summary = card.locator(".group-card-summary").inner_text()
        self.assertIn("Running", summary)
        self.assertNotIn("idle", summary)
        expect(card.locator(".activity-dot")).to_have_attribute(
            "aria-label", "Lab running"
        )
        self.assertRegex(summary, r" · \d+ terminals?$")

    def test_a_running_labs_card_shows_its_key_to_match_host_tools(self) -> None:
        registry.groups.assign("learner2", ["ospf-lab"])
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        card = page.locator("article[aria-label='Group learner2']")
        self.assertEqual(card.locator(".group-card-key").count(), 0)

        page.get_by_role("button", name="Inspect Group learner2", exact=True).click()
        page.locator("button[data-action='start'][data-group='learner2']").click()
        page.wait_for_selector("button[data-action='stop'][data-group='learner2']")

        # The token `ovs-vsctl show` and `docker ps` print on the host.
        key = self.launcher.children[0].key
        self.assertEqual(card.locator(".group-card-key").inner_text(), f"Lab key {key}")
        self.assertEqual(card.locator(".group-card-key code").inner_text(), key)


class OverviewSubtabsKeyboardTests(MultiLabBrowserCase):
    """Arrow keys move the Overview subtab strip, per the ARIA Tabs pattern:
    real key presses, not clicks — WCAG 2.2 AA operability for the subtabs."""

    def test_keyboard_opens_and_closes_group_details(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        group = page.get_by_role("button", name="Inspect Group learner1", exact=True)
        group.focus()
        page.keyboard.press("Enter")
        expect(page.locator("#overview-group-details")).to_be_visible()
        expect(group).to_have_attribute("aria-expanded", "true")
        page.get_by_role("button", name="Close Group details", exact=True).focus()
        page.keyboard.press("Enter")
        expect(page.locator("#overview-group-details")).not_to_be_visible()
        expect(group).to_be_focused()
        expect(group).to_have_attribute("aria-expanded", "false")


class SingleLabModeUnchangedTests(LiveServerCase):
    """With the mode unset, no Group or Assignment control is rendered."""

    def test_neither_group_badge_nor_dashboard_appears(self) -> None:
        with self.signed_in_page(role="instructor") as page:
            expect(page.locator("#group-badge")).to_have_count(0)
            self.assertEqual(
                page.evaluate(
                    "() => document.getElementById('instructor-dashboard').style.display"
                ),
                "none",
            )
            expect(page.locator("#workspace-monitor")).not_to_be_visible()
            page.locator("#account-menu-btn").click()
            expect(page.locator("#workspace-monitor-btn")).to_be_visible()


class OverviewControlHeightTests(MultiLabBrowserCase):
    """Every control in a row on the Class Overview is the same 32px tall."""

    HEIGHTS = """sel => [...document.querySelectorAll(sel)].filter(e => e.offsetParent !== null)
        .map(e => [e.getAttribute('aria-label') || e.textContent.trim(), e.getBoundingClientRect().height])"""

    def test_group_card_and_overview_controls_are_32px(self) -> None:
        registry.groups.assign("learner2", ["static-lab"])
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.get_by_role("button", name="Inspect Group learner2", exact=True).click()
        expect(page.get_by_role("button", name="Start Lab for learner2", exact=True)).to_be_visible()
        controls = page.evaluate(self.HEIGHTS, ", ".join((
            ".group-card button", ".group-card select",
            ".instructor-panel-header button", ".classroom-filters input",
            ".classroom-filters select", ".group-navigation-controls input",
            "#overview-details-close",
        )))
        self.assertGreaterEqual(len(controls), 8)
        for name, height in controls:
            with self.subTest(control=name):
                self.assertAlmostEqual(height, 32, delta=0.5)


class LabTabstripTests(MultiLabBrowserCase):
    """Instructor Group navigation and the Learner's own Group binding."""

    def test_the_instructor_sees_bounded_tabs_and_all_groups_in_selector(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        expect(page.get_by_role("tablist", name="Labs", exact=True)).to_be_visible()
        expect(page.locator("#group-badge")).to_have_count(0)
        expect(page.locator("#lab-tabstrip .lab-tab")).to_have_count(3)
        self.assertEqual(
            page.locator("#lab-tabstrip .lab-tab:visible").all_inner_texts(),
            ["Overview", "Cross-connects"],
        )
        page.get_by_role("combobox", name="Select Group", exact=True).click()
        choices = page.locator("#group-navigation-select-options [role=option]")
        self.assertEqual(choices.count(), 3)
        for name in ("instructor1", "learner1", "learner2"):
            expect(choices.filter(has_text=name)).to_have_count(1)
        expect(page.locator("#lab-tab-overview")).to_have_attribute(
            "aria-selected", "true"
        )

    def test_selecting_a_group_tab_hides_the_listing_and_binds_to_its_lab(self) -> None:
        registry.groups.assign("learner1", ["ospf-lab"])
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator("button[data-action='start'][data-group='learner1']").click()
        page.wait_for_selector("button[data-action='stop'][data-group='learner1']")
        key = self.launcher.children[0].key

        self.select_group(page, "learner1")
        page.wait_for_function(f"() => location.pathname === '/labs/{key}'")
        self.assertEqual(
            page.evaluate(
                "() => document.getElementById('instructor-dashboard').style.display"
            ),
            "none",
        )
        self.assertEqual(page.locator("#lab-name").inner_text(), "OSPF Routing Lab")

    def test_the_switch_button_on_a_card_selects_the_groups_tab(self) -> None:
        registry.groups.assign("learner1", ["ospf-lab"])
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.wait_for_selector("#instructor-dashboard .group-summary:visible")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator("button[data-action='start'][data-group='learner1']").click()
        page.wait_for_selector(
            "button[data-action='switch-tab'][data-group='learner1']"
        )
        key = self.launcher.children[0].key

        page.locator("button[data-action='switch-tab'][data-group='learner1']").click()
        page.wait_for_function(f"() => location.pathname === '/labs/{key}'")
        self.assertEqual(
            page.evaluate(
                "() => document.getElementById('instructor-dashboard').style.display"
            ),
            "none",
        )
        self.assertEqual(page.locator("#lab-name").inner_text(), "OSPF Routing Lab")

    def test_selecting_overview_shows_the_listing_again(self) -> None:
        """Overview brings the class-wide listing back after a Group tab hid it."""
        page: Page = self.signed_in_as("instructor1", "instructor")
        page.request.post(
            self.base_url + "/api/labs",
            data={"example_id": "static-lab", "group": "instructor1"},
        )
        page.reload()
        self.select_group(page, "instructor1")
        self.assertEqual(
            page.evaluate(
                "() => document.getElementById('instructor-dashboard').style.display"
            ),
            "none",
        )

        page.locator("#lab-tabstrip .lab-tab", has_text="Overview").click()
        self.assertEqual(
            page.evaluate(
                "() => document.getElementById('instructor-dashboard').style.display"
            ),
            "",
        )
        self.assertTrue(page.locator("#instructor-dashboard").is_visible())

    def test_the_learner_sees_their_group_and_login_without_group_navigation(self) -> None:
        registry.groups.assign("learner1", ["ospf-lab"])
        page: Page = self.signed_in_as("learner1", "learner")
        expect(page.locator("#workspace-title")).to_have_text("Labs / learner1")
        expect(page.locator("#lab-tabstrip")).not_to_be_visible()
        expect(page.locator("#group-badge")).to_have_count(0)
        # The breadcrumb names the Group; the account menu names the login,
        # as it does in Single-Lab Mode.
        expect(page.locator("#account-menu-btn")).to_contain_text("learner1")
        self.assertEqual(page.locator("#app > header").inner_text().count("learner1"), 2)

    def test_arrow_keys_move_the_lab_tabstrip_selection(self) -> None:
        """Real key presses, not clicks — the ARIA Tabs pattern the tabstrip
        implements (roving tabindex, ArrowLeft/ArrowRight) actually works."""
        page: Page = self.signed_in_as("instructor1", "instructor")
        response = page.request.post(
            self.base_url + "/api/labs",
            data={"example_id": "static-lab", "group": "instructor1"},
        )
        page.goto(self.base_url + "/labs/" + response.json()["key"])
        page.locator("#lab-tab-overview").click()
        tab_ids = page.locator("#lab-tabstrip .lab-tab").evaluate_all(
            "els => els.map(el => el.id)"
        )
        self.assertGreaterEqual(len(tab_ids), 2)
        self.assertEqual(tab_ids[0], "lab-tab-overview")

        page.locator(f"#{tab_ids[0]}").focus()
        page.keyboard.press("ArrowRight")
        self.assertEqual(page.evaluate("() => document.activeElement.id"), tab_ids[1])
        self.assertEqual(
            page.locator(f"#{tab_ids[1]}").get_attribute("aria-selected"), "true"
        )
        self.assertEqual(
            page.locator(f"#{tab_ids[0]}").get_attribute("aria-selected"), "false"
        )
        self.assertEqual(page.locator(f"#{tab_ids[0]}").get_attribute("tabindex"), "-1")
        # Selecting another tab via the keyboard hides the Overview panel,
        # exactly as a click does.
        self.assertEqual(
            page.evaluate(
                "() => document.getElementById('instructor-dashboard').style.display"
            ),
            "none",
        )

        # ArrowLeft from the first Group tab wraps back to the last tab.
        page.locator(f"#{tab_ids[0]}").focus()
        page.keyboard.press("ArrowLeft")
        self.assertEqual(page.evaluate("() => document.activeElement.id"), tab_ids[-1])
        self.assertEqual(
            page.locator(f"#{tab_ids[-1]}").get_attribute("aria-selected"), "true"
        )
        self.assertEqual(page.locator(f"#{tab_ids[-1]}").get_attribute("tabindex"), "0")

    def test_own_lab_link_selects_its_workspace_and_root_keeps_overview(self) -> None:
        """A direct own-Lab link reveals its controls without changing root login."""
        page: Page = self.signed_in_as("instructor1", "instructor")
        response = page.request.post(
            self.base_url + "/api/labs",
            data={"example_id": "static-lab", "group": "instructor1"},
        )
        self.assertEqual(response.status, 200)
        key = response.json()["key"]
        page.goto(f"{self.base_url}/labs/{key}")
        own = page.get_by_role("tab", name="instructor1", exact=True)
        overview = page.get_by_role("tab", name="Overview", exact=True)
        expect(own).to_have_attribute("aria-selected", "true")
        expect(own).to_have_attribute("tabindex", "0")
        expect(overview).to_have_attribute("aria-selected", "false")
        expect(page.locator("#workspace-title")).to_have_text("Labs / instructor1")
        expect(page.locator("#lab-crumb")).to_have_text("Static Routing Lab")
        expect(page.locator("#lab-crumb")).to_have_attribute("aria-current", "page")
        expect(
            page.get_by_role("img", name="Network topology visualization")
        ).to_be_visible()
        page.reload()
        expect(own).to_have_attribute("aria-selected", "true")
        page.goto(self.base_url + "/")
        expect(overview).to_have_attribute("aria-selected", "true")
        expect(page.locator("#workspace-title")).to_have_text("Class Overview")
        # The Overview is not a Lab: no Lab step, the title is the current page.
        expect(page.locator("#lab-crumb")).to_be_hidden()
        expect(page.locator("#lab-crumb")).not_to_have_attribute("aria-current", "page")
        expect(page.locator("#workspace-title").locator("xpath=..")).to_have_attribute(
            "aria-current", "page"
        )


class CrossConnectsPageTests(MultiLabBrowserCase):
    """The Cross-connects tab sits after Overview and opens its own page, for the Instructor only.

    Set up as ``CrossConnectBrowserTests`` is: the root namespace's ``ip`` and
    ``ovs-vsctl`` are fakes, and each Group's Lab Example has an External Interface.
    learner1's and learner2's Labs share an address, so connecting them makes a duplicate;
    learner3's and learner4's differ in address and AS, so they do not.
    """

    USERS = MultiLabBrowserCase.USERS + ",learner3:lab12345:learner,learner4:lab12345:learner"

    def setUp(self) -> None:
        super().setUp()
        self.kernel, _ = fake_root_namespace(self)
        self.external = _ExternalLauncher(
            {
                "ospf-lab": ("10.77.0.1/24", 65001),
                "static-lab": ("10.77.0.1/24", 65002),
                "bgp-lab": ("10.77.0.3/24", 65003),
                "transit-isp-lab": ("10.77.0.4/24", 65004),
            },
            self.kernel,
        )
        launcher = patch.object(registry.lab_service, "launcher", self.external)
        launcher.start()
        self.addCleanup(launcher.stop)
        vtysh = patch.object(RoutingQueryService, "run_vtysh", side_effect=_running_config)
        vtysh.start()
        self.addCleanup(vtysh.stop)
        # A test that ends with something disabled or marked must not leave it so for the next.
        use_fresh_cross_connects(self)
        # An Uplink is refused until this server has an Uplink address; the Lab's host holds none, as behind a NAT.
        address = patch.object(settings, "uplink_address", "203.0.113.10")
        address.start()
        self.addCleanup(address.stop)
        registry.groups.assign("learner1", ["ospf-lab"])
        registry.groups.assign("learner2", ["static-lab"])
        registry.groups.assign("learner3", ["bgp-lab"])
        registry.groups.assign("learner4", ["transit-isp-lab"])

    def start_and_join(self, page: Page) -> None:
        """Start learner1's and learner2's Labs and connect their External Interfaces as class1, by the API.

        The two Labs share one address, so the Cross-connect has a duplicate.
        """
        self.join(page, self.start_pair(page))

    def start_pair(self, page: Page) -> list[dict[str, str]]:
        """Start learner1's and learner2's Labs by the API and return their External Interfaces as members."""
        return [
            {"key": self.start_lab(page, group, example), "node": "r1", "interface": "r1-eth1"}
            for group, example in (("learner1", "ospf-lab"), ("learner2", "static-lab"))
        ]

    def join(self, page: Page, members: list[dict[str, str]], name: str = "class1") -> None:
        """Connect the External Interfaces to `name` by the API, confirming the duplicate the preview gives."""
        flags = page.request.post(
            self.base_url + "/api/admin/cross-connects/preview",
            data={"name": name, "members": members, "create": True},
        ).json()["duplicates"]
        created = page.request.post(
            self.base_url + "/api/admin/cross-connects",
            data={"name": name, "members": members, "confirm": True, "seen_duplicates": flags},
        )
        self.assertTrue(created.ok)

    def learner_page(self, username: str, requests: list[str] | None = None) -> Page:
        """A Learner's page beside the Instructor's; the URLs it asks for go to `requests`, when given."""
        assert self.browser is not None
        context = self.browser.new_context()
        context.add_cookies([{
            "name": "session",
            "value": auth.create_session(username, "learner"),
            "url": self.base_url,
        }])
        self.addCleanup(context.close)
        page = context.new_page()
        if requests is not None:
            page.on("request", lambda request: requests.append(request.url))
        page.goto(self.base_url + "/")
        page.wait_for_selector("#app:not(.hidden)")
        return page

    def item_menu(self, page: Page, drawing: Locator, name: str) -> Locator:
        """Open the menu of the Cross-connect `name` from the keyboard; it is open when this returns."""
        drawing.get_by_role("button", name=re.compile(f"^{re.escape(name)}:")).focus()
        page.keyboard.press("Shift+F10")
        menu = page.get_by_role("menu", name=f"Actions for {name}", exact=True)
        expect(menu).to_be_visible()
        return menu

    def uplink_menu(self, page: Page, drawing: Locator, name: str, vni: int) -> Locator:
        """Open the menu of one Uplink of the Cross-connect `name` from the keyboard; it is open when this returns."""
        drawing.get_by_role("button", name=re.compile(rf"^Uplink VNI {vni} → ")).focus()
        page.keyboard.press("Shift+F10")
        menu = page.get_by_role("menu", name=f"Actions for {name}'s Uplink VNI {vni}", exact=True)
        expect(menu).to_be_visible()
        return menu

    def add_equipment_uplink(self, page: Page, drawing: Locator, pass_dhcp_ra: bool) -> None:
        """Give class1 an equipment Uplink to 192.0.2.2 from its menu; the far-end view is open when this returns."""
        self.item_menu(page, drawing, "class1").get_by_role(
            "menuitem", name="Add Uplink…", exact=True
        ).click()
        expect(page.locator("#uplink-modal")).to_be_visible()
        page.get_by_role("radio", name="Real equipment, a router or switch", exact=True).check()
        page.get_by_role("textbox", name="Far end address", exact=True).fill("192.0.2.2")
        page.get_by_role("spinbutton", name="VNI", exact=True).fill("4242")
        if pass_dhcp_ra:
            page.get_by_role("checkbox", name="Pass DHCP and Router Advertisements", exact=True).check()
        page.locator("#uplink-confirm").click()
        expect(page.locator("#uplink-modal-title")).to_have_text("Configure the far end of class1")

    UPLINK_BODY_LAYOUT = """(id) => {
        const body = document.getElementById(id);
        const footer = body.querySelector('.cross-connect-actions');
        const dialog = body.closest('.modal-content');
        const box = el => el.getBoundingClientRect();
        // A scroller's own overflow is clipped and read by scrolling it, so it is not content beside the footer.
        const clipped = el => {
            for (let p = el.parentElement; p && p !== body; p = p.parentElement) {
                const overflow = getComputedStyle(p).overflowY;
                if ((overflow === 'auto' || overflow === 'scroll') && p.scrollHeight > p.clientHeight) return true;
            }
            return false;
        };
        const content = [...body.querySelectorAll('*')].filter(el => !footer.contains(el) && !clipped(el));
        return {
            viewport: window.innerHeight,
            dialogBottom: box(dialog).bottom,
            bodyScrolls: body.scrollHeight > body.clientHeight,
            bodyBottom: box(body).bottom,
            footerTop: box(footer).top,
            footerBottom: box(footer).bottom,
            lowestContent: Math.max(...content.map(el => box(el).bottom)),
        };
    }"""

    def open_drawing(self, page: Page) -> Locator:
        """Select the Cross-connects tab and return the drawing, once class1 is on it."""
        page.get_by_role("tab", name="Cross-connects", exact=True).click()
        drawing = page.get_by_role("region", name="Cross-connects drawing", exact=True)
        expect(drawing.get_by_role("button", name=re.compile("^class1:"))).to_be_visible()
        return drawing

    def details_panel(self, page: Page) -> Locator:
        """The Details panel, whose name follows its heading (``class1 · Details``)."""
        return page.get_by_role("region", name=re.compile(r"Details$"))

    def drawn_texts(self, drawing: Locator) -> list[str]:
        """The visible text of the drawing: its SVG text elements."""
        return drawing.locator("svg text").evaluate_all("els => els.map(e => e.textContent)")

    def not_connected_button(self, page: Page, group: str, name: str) -> Locator:
        """A Group's *Connect to…* or *New Cross-connect…* button in the Not connected list."""
        return page.locator("#cross-connects-unconnected-list li").filter(has_text=f"{group}:").get_by_role(
            "button", name=name, exact=True
        )

    def join_lab_alone(self, page: Page, group: str, example: str, name: str) -> str:
        """Start a Group's Lab and connect its External Interface alone as `name`, by the API; return its key."""
        key = self.start_lab(page, group, example)
        created = page.request.post(
            self.base_url + "/api/admin/cross-connects",
            data={"name": name, "members": [{"key": key, "node": "r1", "interface": "r1-eth1"}]},
        )
        self.assertTrue(created.ok)
        return key

    def test_the_instructor_sees_the_tab_after_overview(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")

        expect(page.get_by_role("tab", name="Cross-connects", exact=True)).to_be_visible()
        self.assertEqual(
            page.locator("#lab-tabstrip .lab-tab:visible").all_inner_texts(),
            ["Overview", "Cross-connects"],
        )

    def test_a_learner_sees_no_cross_connects_tab(self) -> None:
        page = self.signed_in_as("learner1", "learner")

        expect(page.locator("#lab-tab-cross-connects")).to_have_count(0)

    def test_selecting_the_tab_shows_the_page_and_selecting_overview_hides_it(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        page.get_by_role("tab", name="Cross-connects", exact=True).click()

        panel = page.get_by_role("tabpanel", name="Cross-connects", exact=True)
        expect(panel).to_be_visible()
        expect(page.get_by_role("heading", name="Cross-connects", level=2, exact=True)).to_have_count(0)
        expect(page.locator("#workspace-title")).to_have_text("Cross-connects")
        expect(page.get_by_role("button", name="New Cross-connect…", exact=True)).to_be_visible()
        expect(page.locator("#instructor-dashboard")).to_be_hidden()

        page.get_by_role("tab", name="Overview", exact=True).click()
        expect(panel).to_be_hidden()
        expect(page.locator("#instructor-dashboard")).to_be_visible()
        expect(page.locator("#workspace-title")).to_have_text("Class Overview")

    def test_with_no_lab_running_the_page_says_how_a_lab_gets_an_external_interface(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        page.get_by_role("tab", name="Cross-connects", exact=True).click()

        panel = page.get_by_role("tabpanel", name="Cross-connects", exact=True)
        expect(panel.get_by_role("heading", name="No Labs to connect yet", exact=True)).to_be_visible()
        expect(panel).to_contain_text("Start a Lab that has an External Interface.")
        expect(panel).to_contain_text("Interfaces tab in Lab Authoring")

    def test_new_cross_connect_waits_for_a_lab_that_can_be_connected(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        page.get_by_role("tab", name="Cross-connects", exact=True).click()
        new = page.locator("#cross-connects-new")
        expect(page.get_by_role("heading", name="No Labs to connect yet", exact=True)).to_be_visible()
        expect(new).to_be_disabled()

        key = self.start_lab(page, "learner3", "bgp-lab")
        expect(new).to_be_enabled(timeout=15000)

        stopped = page.request.post(self.base_url + f"/api/labs/{key}/stop")
        self.assertTrue(stopped.ok, stopped.text())
        expect(new).to_be_disabled(timeout=15000)

    def test_the_drawing_draws_the_chosen_cross_connect_and_its_names_are_in_accessible_names(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)

        self.assertEqual(
            sorted(self.drawn_texts(drawing)),
            sorted(["DUPLICATE", "class1", "learner1", "learner2", "OSPF Routing Lab", "Static Routing Lab"]),
        )
        # Each item's name is the item and its state; the rest is in Details.
        expect(drawing.get_by_role("button", name="learner1: OSPF Routing Lab", exact=True)).to_be_visible()
        expect(drawing.get_by_role("button", name="class1: 2 Labs, DUPLICATE", exact=True)).to_be_visible()
        expect(drawing.get_by_role("button", name=re.compile(r"^learner2's r1-eth1 on r1.*class1"))).to_be_visible()

    def test_a_cross_connect_with_a_duplicate_carries_a_badge_and_a_clean_one_does_not(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        self.assertEqual(self.drawn_texts(drawing).count("DUPLICATE"), 1)

        page.request.delete(self.base_url + "/api/admin/cross-connects/class1")
        members = []
        for group, example in (("learner3", "bgp-lab"), ("learner4", "transit-isp-lab")):
            result = page.request.post(
                self.base_url + "/api/labs", data={"group": group, "example_id": example}
            )
            members.append({"key": result.json()["key"], "node": "r1", "interface": "r1-eth1"})
        created = page.request.post(
            self.base_url + "/api/admin/cross-connects", data={"name": "class2", "members": members}
        )
        self.assertTrue(created.ok)
        expect(drawing.get_by_role("button", name=re.compile("^class2:"))).to_be_visible(timeout=15000)
        self.assertNotIn("DUPLICATE", self.drawn_texts(drawing))

    def test_the_details_panel_follows_focus(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        details = self.details_panel(page)

        expect(details.get_by_role("heading", name="class1 · Details", exact=True)).to_be_visible()
        expect(details.get_by_role("columnheader", name="Group", exact=True)).to_be_visible()
        expect(details.get_by_role("columnheader", name="AS", exact=True)).to_have_count(0)
        expect(details).to_contain_text("DUPLICATE")
        expect(details).to_contain_text("share 10.77.0.1")
        # Details hold facts only, and its one button folds the panel: every action is in an item's menu.
        expect(details.get_by_role("button")).to_have_count(1)
        expect(details.get_by_role("button", name="Collapse", exact=True)).to_be_visible()
        expect(details).to_contain_text("Click an item in the drawing, or press Enter on it, for its actions.")
        expect(details.get_by_role("columnheader", name="Far end", exact=True)).to_have_count(0)

        drawing.get_by_role("button", name=re.compile("^learner2:")).focus()
        expect(details.get_by_role("heading", name="class1 · Details", exact=True)).to_be_visible()

    def test_one_tab_stop_enters_the_drawing_and_arrows_move_between_items(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        items = drawing.locator("svg [data-key]")

        self.assertEqual(drawing.locator("svg [tabindex='0']").count(), 1)
        first = drawing.locator("svg [tabindex='0']")
        first.focus()
        before = page.evaluate("() => document.activeElement.dataset.key")
        page.keyboard.press("ArrowRight")
        after = page.evaluate("() => document.activeElement.dataset.key")
        self.assertNotEqual(before, after)
        self.assertGreater(items.count(), 2)
        page.keyboard.press("Tab")
        self.assertEqual(page.evaluate("() => document.activeElement.closest('svg')"), None)

    def test_a_group_with_no_running_lab_is_named_in_the_not_shown_line(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        self.open_drawing(page)

        panel = page.get_by_role("tabpanel", name="Cross-connects", exact=True)
        expect(panel).to_contain_text("not shown")
        expect(panel).to_contain_text("learner3")
        expect(panel).to_contain_text("Their Labs are not running or have no External Interface.")

    def test_the_list_chooses_a_cross_connect_by_click_and_the_drawing_follows(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        self.join_lab_alone(page, "learner3", "bgp-lab", "class2")
        drawing = self.open_drawing(page)
        first = page.get_by_role("option", name=re.compile("^class1"))
        second = page.get_by_role("option", name=re.compile("^class2"))
        expect(first).to_have_attribute("aria-selected", "true")

        second.click()

        expect(second).to_have_attribute("aria-selected", "true")
        expect(first).to_have_attribute("aria-selected", "false")
        expect(drawing.get_by_role("button", name=re.compile("^class2:"))).to_be_visible()
        expect(drawing.get_by_role("button", name=re.compile("^class1:"))).to_have_count(0)

    def test_the_list_moves_by_arrow_keys_and_chooses_by_enter_and_space(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        self.join_lab_alone(page, "learner3", "bgp-lab", "class2")
        drawing = self.open_drawing(page)
        first = page.get_by_role("option", name=re.compile("^class1"))
        second = page.get_by_role("option", name=re.compile("^class2"))
        first.focus()

        page.keyboard.press("ArrowDown")
        expect(second).to_be_focused()
        # Moving is not choosing: the drawing still shows class1.
        expect(first).to_have_attribute("aria-selected", "true")
        page.keyboard.press("Enter")
        expect(second).to_have_attribute("aria-selected", "true")
        expect(second).to_be_focused()
        expect(drawing.get_by_role("button", name=re.compile("^class2:"))).to_be_visible()

        page.keyboard.press("ArrowUp")
        page.keyboard.press("Space")
        expect(first).to_have_attribute("aria-selected", "true")
        expect(drawing.get_by_role("button", name=re.compile("^class1:"))).to_be_visible()

    def test_the_overview_link_opens_the_page_on_its_own_cross_connect(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        self.join_lab_alone(page, "learner3", "bgp-lab", "class2")
        page.reload()

        page.get_by_role("row").filter(has_text="learner3").get_by_role("button", name="class2", exact=True).click()

        drawing = page.get_by_role("region", name="Cross-connects drawing", exact=True)
        expect(drawing.get_by_role("button", name=re.compile("^class2:"))).to_be_focused()
        expect(page.get_by_role("option", name=re.compile("^class2"))).to_have_attribute("aria-selected", "true")

    def test_a_chosen_cross_connect_stays_chosen_when_the_listing_refreshes(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        self.join_lab_alone(page, "learner3", "bgp-lab", "class2")
        key = self.start_lab(page, "learner4", "transit-isp-lab")
        drawing = self.open_drawing(page)
        page.get_by_role("option", name=re.compile("^class2")).click()
        expect(drawing.get_by_role("button", name=re.compile("^class2:"))).to_be_visible()

        created = page.request.post(
            self.base_url + "/api/admin/cross-connects",
            data={"name": "class3", "members": [{"key": key, "node": "r1", "interface": "r1-eth1"}]},
        )
        self.assertTrue(created.ok)
        expect(page.get_by_role("option", name=re.compile("^class3"))).to_be_visible(timeout=15000)
        expect(page.get_by_role("option", name=re.compile("^class2"))).to_have_attribute("aria-selected", "true")
        expect(drawing.get_by_role("button", name=re.compile("^class2:"))).to_be_visible()

    def test_a_running_lab_on_no_cross_connect_is_listed_under_not_connected_with_its_actions(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_lab(page, "learner3", "bgp-lab")
        page.get_by_role("tab", name="Cross-connects", exact=True).click()

        expect(page.get_by_role("heading", name="Not connected", exact=True)).to_be_visible()
        expect(self.not_connected_button(page, "learner3", "New Cross-connect…")).to_be_visible()
        connect = self.not_connected_button(page, "learner3", "Connect to…")
        connect.click()
        menu = page.get_by_role("menu", name="Actions for learner3", exact=True)
        expect(menu).to_be_visible()
        expect(menu.get_by_role("menuitem", name="New Cross-connect…", exact=True)).to_be_visible()
        page.keyboard.press("Escape")
        expect(menu).to_be_hidden()
        expect(connect).to_be_focused()

    def test_at_375_px_the_list_sits_above_the_drawing_and_the_details_below_it(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        page.set_viewport_size({"width": 375, "height": 800})
        self.start_and_join(page)
        self.open_drawing(page)

        listing = page.locator("#cross-connects-list").bounding_box()
        canvas = page.locator("#cross-connects-canvas").bounding_box()
        details = self.details_panel(page).bounding_box()
        assert listing is not None and canvas is not None and details is not None
        self.assertLess(listing["y"], canvas["y"])
        self.assertLess(canvas["y"], details["y"])
        self.assertLessEqual(
            page.evaluate("() => document.documentElement.scrollWidth"),
            page.evaluate("() => document.documentElement.clientWidth"),
        )

    def test_the_page_fills_the_window_below_the_tabs_at_1280_by_800(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        page.set_viewport_size({"width": 1280, "height": 800})
        self.start_and_join(page)
        self.open_drawing(page)

        # The page runs down to the workspace status line that every tab shares, not to the window's edge.
        page_box = page.locator("#cross-connects-page").bounding_box()
        status = page.locator("#app > .workspace-status-line").bounding_box()
        assert page_box is not None and status is not None
        self.assertGreaterEqual(page_box["y"] + page_box["height"], status["y"] - 1)

    DUAL_STACK = "2001:db8:abcd:1234:5678:9abc:def0:1234/64"

    def dual_stack(self, page: Page) -> None:
        """Give every External Interface the listing shows a long IPv6 address beside its IPv4 one."""

        def add(route: Any) -> None:
            if route.request.method != "GET":
                route.continue_()
                return
            data = route.fetch().json()
            for group in data["groups"]:
                for entry in group["external_interfaces"]:
                    entry["addresses"] = [*entry["addresses"], self.DUAL_STACK]
            route.fulfill(json=data)

        page.route("**/api/admin/cross-connects", add)

    def large_class(
        self,
        page: Page,
        groups: int = 20,
        two_on_class1: int | None = None,
        on_class1: int | None = None,
        uplink: dict[str, Any] | None = None,
        rename: dict[str, str] | None = None,
    ) -> None:
        """Rewrite the Cross-connect listing into a class of `groups` Groups (6, 12 or 20), as ``dual_stack`` does.

        The Groups are ``group01``..``groupNN``, each with one External Interface and every
        fourth with a second on no Cross-connect; the last has one on none. ``class1`` holds most
        of them, with one Uplink and a disabled member (group03); ``class2`` holds group02 and every
        seventh; ``class3`` holds group01's second Interface. With ``two_on_class1`` N, groupN
        has two Interfaces on ``class1`` and only its second is disabled. Every GET differs from the last, so
        each poll redraws the page. With ``on_class1`` N, the first N Groups are all on ``class1`` and the rest on
        ``class2``. ``uplink`` overrides fields of ``class1``'s Uplink. ``rename`` maps a Cross-connect's name to
        another as the listing is read, so a test can change it between polls.
        """
        ticks = itertools.count()

        def interface(group: int, number: int, on: str | None) -> dict[str, Any]:
            return {
                "node": "r1", "interface": f"ext{number}", "cross_connect": on,
                "addresses": [f"10.1.{group}.{number}/24", f"2001:db8:{group}::{number}/64"],
                "asns": [str(64500 + group)],
            }

        def placement(group: int) -> list[str | None]:
            if group == 1:
                return ["class1", "class3"]
            if on_class1 is not None:
                return ["class1" if group <= on_class1 else "class2"]
            if group == groups:
                return [None]
            if group == two_on_class1:
                return ["class1", "class1"]
            first = "class2" if group in (2, 7, 14) else "class1"
            return [first, None] if group % 4 == 0 else [first]

        def rewrite(route: Any) -> None:
            if route.request.method != "GET":
                route.continue_()
                return
            data = route.fetch().json()
            labs: list[dict[str, Any]] = []
            for group in range(1, groups + 1):
                labs.append({
                    "key": f"fake-{group:02d}", "group": f"group{group:02d}", "example": "customer-site",
                    "status": "running",
                    "external_interfaces": [interface(group, n + 1, on) for n, on in enumerate(placement(group))],
                })
            data["groups"] = labs
            data["cross_connects"] = [
                {
                    "name": name,
                    "members": [
                        {"key": lab["key"], "node": "r1", "interface": entry["interface"],
                         "disabled": name == "class1" and (lab["group"] == "group03" or (
                             lab["group"] == f"group{two_on_class1 or 0:02d}" and entry["interface"] == "ext2"))}
                        for lab in labs for entry in lab["external_interfaces"] if entry["cross_connect"] == name
                    ],
                    "uplinks": [{
                        "kind": "server", "far_end": "192.0.2.20", "vni": 5001, "port": 4789, "mtu": 1500,
                        "far_end_state": "up", "last_heard_seconds": 3, "far_end_window_seconds": 30,
                        "disabled": False, "disabled_reason": None, "rstp_blocked": False,
                        "pass_dhcp_ra": False, "snippets": None, **(uplink or {}),
                    }] if name == "class1" else [],
                    "duplicates": [], "member_mtu": 1450 if name == "class1" else None,
                    "rstp": False, "hub": False, "rstp_role": None,
                }
                for name in ("class1", "class2", "class3")
            ]
            data["tick"] = next(ticks)
            text = json.dumps(data)
            for old, new in (rename or {}).items():
                text = text.replace(f'"{old}"', f'"{new}"')
            route.fulfill(body=text, content_type="application/json")

        page.route("**/api/admin/cross-connects", rewrite)
        # A poll in flight when the page closes would raise "Response has been disposed" in the route.
        self.addCleanup(page.unroute_all, behavior="ignoreErrors")

    def height_of(self, locator: Locator) -> float:
        """The height of what `locator` finds, in pixels."""
        box = locator.bounding_box()
        assert box is not None
        return box["height"]

    def open_large_class(
        self,
        page: Page,
        groups: int = 20,
        width: int = 1440,
        height: int = 900,
        two_on_class1: int | None = None,
        on_class1: int | None = None,
        uplink: dict[str, Any] | None = None,
    ) -> Locator:
        """Open the Cross-connects page on a class of `groups` Groups at `width` x `height`; return its drawing."""
        page.set_viewport_size({"width": width, "height": height})
        self.large_class(page, groups, two_on_class1, on_class1, uplink)
        return self.open_drawing(page)

    def settle(self, page: Page) -> None:
        """Wait until the browser has laid out and painted what a click or resize changed, as two frames do.

        Fit, zoom and Collapse act in the page's own handlers; a resize observer and the redraw that
        follows run in the next frames, so two frames later the drawing's geometry is what it will stay.
        """
        page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")

    def wait_for_dialog_to_settle(self, page: Page, dialog: Locator) -> None:
        """Wait until the dialog's slide-in animation has finished and its layout is painted."""
        self.settle(page)
        dialog.evaluate("el => Promise.all(el.getAnimations({ subtree: true }).map(a => a.finished))")

    def refresh_page(self, page: Page) -> None:
        """Make the Cross-connects page read the listing again now, as its poll does."""
        page.evaluate(
            "async () => (await import('/static/js/lab/cross-connects-page.js')).refreshCrossConnectsPageNow()"
        )
        self.settle(page)

    def test_the_details_panel_is_named_by_its_heading(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(page)
        expect(page.get_by_role("region", name="class1 · Details", exact=True)).to_be_visible()
        page.get_by_role("option", name=re.compile("^class2")).click()
        expect(page.get_by_role("region", name="class2 · Details", exact=True)).to_be_visible()
        expect(page.get_by_role("region", name="class1 · Details", exact=True)).to_have_count(0)

    def test_a_focus_wanted_for_a_cross_connect_the_listing_lacks_never_fires_on_a_later_draw(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        rename: dict[str, str] = {}
        page.set_viewport_size({"width": 1440, "height": 900})
        self.large_class(page, rename=rename)
        drawing = self.open_drawing(page)
        page.evaluate(
            "async () => (await import('/static/js/lab/cross-connects-page.js')).openCrossConnectsPage('ghost')"
        )
        rename["class3"] = "ghost"
        self.refresh_page(page)
        option = page.get_by_role("option", name=re.compile("^ghost"))
        option.click()
        expect(drawing.get_by_role("button", name=re.compile("^ghost:"))).to_be_visible()
        expect(option).to_be_focused()

    def test_the_canvas_and_the_details_panel_share_the_right_column_three_to_two(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(page)
        canvas = page.get_by_role("region", name="Cross-connects drawing", exact=True).bounding_box()
        details = self.details_panel(page).bounding_box()
        assert canvas is not None and details is not None
        ratio = canvas["height"] / details["height"]
        self.assertGreater(ratio, 1.2)
        self.assertLess(ratio, 1.8)

    def test_the_details_header_is_one_line_and_collapses_to_give_the_canvas_the_height(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        drawing = self.open_large_class(page)
        details = self.details_panel(page)
        heading = details.get_by_role("heading", name="class1 · Details", exact=True)
        collapse = details.get_by_role("button", name="Collapse", exact=True)
        expect(heading).to_be_visible()
        expect(collapse).to_have_attribute("aria-expanded", "true")
        head, button = heading.bounding_box(), collapse.bounding_box()
        assert head is not None and button is not None
        self.assertLess(abs((head["y"] + head["height"] / 2) - (button["y"] + button["height"] / 2)), 6)
        before = self.height_of(drawing)

        collapse.click()
        expand = details.get_by_role("button", name="Expand", exact=True)
        expect(expand).to_have_attribute("aria-expanded", "false")
        expect(details.get_by_role("table")).to_have_count(0)
        self.assertGreater(self.height_of(drawing), before + 100)
        self.assertLess(self.height_of(details), 70)
        expand.click()
        expect(details.get_by_role("table").first).to_be_visible()
        expect(details.get_by_role("button", name="Collapse", exact=True)).to_have_attribute("aria-expanded", "true")

    def test_a_collapsed_details_panel_stays_collapsed_through_a_refresh_and_another_choice(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(page)
        details = self.details_panel(page)
        details.get_by_role("button", name="Collapse", exact=True).click()

        self.refresh_page(page)
        expect(details.get_by_role("button", name="Expand", exact=True)).to_have_attribute("aria-expanded", "false")
        page.get_by_role("option", name=re.compile("^class2")).click()
        expect(details.get_by_role("heading", name="class2 · Details", exact=True)).to_be_visible()
        expect(details.get_by_role("button", name="Expand", exact=True)).to_have_attribute("aria-expanded", "false")
        expect(details.get_by_role("table")).to_have_count(0)

    def test_six_member_rows_show_with_the_panel_open_at_1440_by_900_with_20_groups(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(page)
        details = self.details_panel(page)
        panel = details.bounding_box()
        assert panel is not None
        rows = details.get_by_role("table").first.get_by_role("row")
        visible = 0
        for n in range(1, rows.count()):
            box = rows.nth(n).bounding_box()
            if box and box["y"] + box["height"] <= panel["y"] + panel["height"] + 1:
                visible += 1
        self.assertGreaterEqual(visible, 6)

    def test_the_member_table_has_four_columns_addresses_on_one_line_and_no_as(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(page)
        details = self.details_panel(page)
        table = details.get_by_role("table").first
        headers = [h.inner_text() for h in table.get_by_role("columnheader").all()]
        self.assertEqual(headers, ["Group", "Lab", "Interface", "Addresses"])
        expect(details.get_by_text("AS", exact=True)).to_have_count(0)
        self.assertNotIn("64501", table.inner_text())
        row = table.get_by_role("row").nth(1)
        addresses = row.get_by_role("cell").nth(2)
        self.assertIn("10.1.1.1/24 · 2001:db8:1::1/64", addresses.inner_text().replace("\xa0", " "))
        spans = addresses.locator("span")
        first, second = (spans.nth(n).bounding_box() for n in (0, 1))
        assert first is not None and second is not None
        self.assertLess(abs(second["y"] - first["y"]), 4)

    def test_a_long_dual_stack_address_still_breaks_after_a_colon_on_a_narrow_screen(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        page.set_viewport_size({"width": 800, "height": 900})
        self.dual_stack(page)
        self.open_drawing(page)
        details = self.details_panel(page)
        addresses = details.get_by_role("table").first.get_by_role("row").nth(1).get_by_role("cell").nth(2)
        expect(addresses).to_contain_text(self.DUAL_STACK)
        self.assertTrue(addresses.evaluate("el => el.scrollWidth <= el.clientWidth"))
        spans = addresses.locator("span")
        first_span, second_span = spans.nth(0).bounding_box(), spans.nth(1).bounding_box()
        assert first_span is not None and second_span is not None
        self.assertGreater(second_span["y"], first_span["y"] + 4)

    def test_a_list_card_for_more_than_five_labs_names_four_and_counts_the_rest(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(page)
        card = page.get_by_role("option", name=re.compile("^class1"))
        text = card.inner_text()
        self.assertEqual(text.count(": customer-site"), 4)
        self.assertRegex(text, r"\+(\d+) more · (\d+) Labs")
        self.assertIn("→ 192.0.2.20", text)
        small = page.get_by_role("option", name=re.compile("^class3")).inner_text()
        self.assertNotIn("more", small)

    def test_a_list_card_for_five_labs_or_fewer_names_every_lab(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(page, groups=6)
        card = page.get_by_role("option", name=re.compile("^class1"))
        expect(card).not_to_contain_text("more")

    def test_not_connected_starts_inside_the_window_at_1440_by_900_with_20_groups(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(page)
        heading = page.get_by_role("heading", name="Not connected", exact=True)
        expect(heading).to_be_visible()
        box = heading.bounding_box()
        assert box is not None
        self.assertLess(box["y"], 900)
        self.assertLess(box["y"] + box["height"], 900)

    # Every box and every drawn line of the Cross-connect, on screen: the Lab boxes, and the lines under them.
    BUS_GEOMETRY = """() => {
        const rect = el => { const b = el.getBoundingClientRect(); return { l: b.left, r: b.right, t: b.top, b: b.bottom }; };
        const boxes = [...document.querySelectorAll('.cross-connects-group')].map(g => ({
            name: g.getAttribute('aria-label'), ...rect(g.querySelector(':scope > rect')) }));
        const lines = [...document.querySelectorAll('.cross-connects-member-lines line')].map(rect);
        const canvas = rect(document.getElementById('cross-connects-canvas'));
        const icon = rect(document.querySelector('.cross-connects-switch circle.cross-connects-disc'));
        const overlap = (a, c, inset) => a.l < c.r - inset && a.r > c.l + inset && a.t < c.b - inset && a.b > c.t + inset;
        const boxOverlaps = [];
        boxes.forEach((a, i) => boxes.slice(i + 1).forEach(c => { if (overlap(a, c, 0)) boxOverlaps.push([a.name, c.name]); }));
        // A stub ends on its own box's edge, so a line may touch a box; it must not enter one.
        const crossings = lines.filter(line => boxes.some(box => overlap(line, box, 2))).length;
        const outside = boxes.filter(b => b.l < canvas.l || b.r > canvas.r || b.t < canvas.t || b.b > canvas.b).map(b => b.name);
        const middle = (icon.t + icon.b) / 2;
        return { boxes, boxOverlaps, crossings, outside, lines: lines.length,
                 above: boxes.filter(b => (b.t + b.b) / 2 < middle).length };
    }"""

    def bus_geometry(self, page: Page) -> dict[str, Any]:
        """The boxes' and lines' geometry of the drawing, on screen."""
        return cast(dict[str, Any], page.evaluate(self.BUS_GEOMETRY))

    def column_count(self, page: Page) -> int:
        """How many columns of Lab boxes the drawing has, by the boxes' left edges."""
        return len({round(box["l"]) for box in self.bus_geometry(page)["boxes"]})

    def places_of_labs(self, page: Page) -> dict[str, tuple[int, int]]:
        """Each Lab's (column index, row order within its column) in the drawing, by geometry."""
        boxes = self.bus_geometry(page)["boxes"]
        lefts = sorted({round(box["l"]) for box in boxes})
        places: dict[str, tuple[int, int]] = {}
        for index, left in enumerate(lefts):
            column = sorted((box for box in boxes if round(box["l"]) == left), key=lambda box: box["t"])
            for row, box in enumerate(column):
                places[box["name"]] = (index, row)
        return places

    def test_the_bus_has_one_column_for_every_five_labs_up_to_six(self) -> None:
        wanted = {6: 2, 10: 2, 11: 3, 15: 3, 16: 4, 20: 4, 21: 5, 24: 5}
        for labs, columns in wanted.items():
            with self.subTest(labs=labs):
                page = self.signed_in_as("instructor1", "instructor")
                self.open_large_class(page, groups=labs, on_class1=labs)
                page.get_by_role("button", name="Fit", exact=True).click()
                self.settle(page)
                self.assertEqual(self.column_count(page), columns)

    def test_six_labs_are_drawn_in_two_columns_expanded_collapsed_and_in_a_tall_window(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(page, groups=9, on_class1=6)
        self.assertEqual(self.column_count(page), 2)
        self.details_panel(page).get_by_role("button", name="Collapse", exact=True).click()
        self.settle(page)
        self.assertEqual(self.column_count(page), 2)
        page.get_by_role("button", name="Fit", exact=True).click()
        self.settle(page)
        geometry = self.bus_geometry(page)
        self.assertEqual(len(geometry["boxes"]), 6)
        self.assertEqual(geometry["above"], 4)
        self.assertEqual(geometry["boxOverlaps"], [])
        self.assertEqual(geometry["crossings"], 0)
        tall = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(tall, groups=9, on_class1=6, height=1200)
        self.assertEqual(self.column_count(tall), 2)

    def test_collapse_and_expand_keep_every_lab_in_its_column_and_row(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(page, groups=12, on_class1=12)
        before = self.places_of_labs(page)
        self.assertEqual(len(before), 12)
        panel = self.details_panel(page)
        panel.get_by_role("button", name="Collapse", exact=True).click()
        self.settle(page)
        self.assertEqual(self.places_of_labs(page), before)
        page.get_by_role("button", name="Expand", exact=True).click()
        self.settle(page)
        self.assertEqual(self.places_of_labs(page), before)

    def test_five_labs_are_drawn_as_today_with_straight_member_lines(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        drawing = self.open_large_class(page, groups=8)
        expect(drawing.locator("line.cross-connects-member-line")).to_have_count(5)
        xs = {round(box["l"]) for box in self.bus_geometry(page)["boxes"]}
        self.assertEqual(len(xs), 1)
        self.assertEqual(drawing.locator(".cross-connects-member-lines > line:not([data-stub])").count(), 0)

    def assert_bus_is_clear(self, groups: int, labs: int, on_class1: int | None = None) -> None:
        """Open `groups` Groups and assert `labs` boxes that neither overlap nor are crossed, fitted and zoomed out."""
        page = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(page, groups=groups, on_class1=on_class1)
        page.get_by_role("button", name="Fit", exact=True).click()
        self.settle(page)
        self.assert_controls_are_clear(page)
        geometry = self.bus_geometry(page)
        self.assertEqual(len(geometry["boxes"]), labs)
        self.assertEqual(geometry["boxOverlaps"], [])
        self.assertEqual(geometry["crossings"], 0)
        self.assertEqual(geometry["outside"], [])
        self.assertGreater(len({round(box["l"]) for box in geometry["boxes"]}), 1)
        for _ in range(3):
            page.get_by_role("button", name="Zoom out", exact=True).click()
        self.settle(page)
        zoomed = self.bus_geometry(page)
        self.assertEqual(zoomed["boxOverlaps"], [])
        self.assertEqual(zoomed["crossings"], 0)

    def test_twelve_labs_are_drawn_without_one_box_overlapping_another_or_a_line_crossing_a_box(self) -> None:
        self.assert_bus_is_clear(12, 12, on_class1=12)

    def test_twenty_labs_on_one_cross_connect_are_drawn_clear_of_each_other_and_inside_the_canvas(self) -> None:
        self.assert_bus_is_clear(20, 20, on_class1=20)

    def test_twenty_four_labs_on_one_cross_connect_are_drawn_clear_of_each_other_and_inside_the_canvas(self) -> None:
        self.assert_bus_is_clear(24, 24, on_class1=24)

    def test_a_stub_is_the_pointer_target_of_its_member_line_and_the_trunk_is_not(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        drawing = self.open_large_class(page)
        page.get_by_role("button", name="Fit", exact=True).click()
        self.settle(page)
        drawing.get_by_role("button", name=re.compile("^group05's ext1")).click()
        expect(page.get_by_role("menu", name=re.compile("^Actions for group05's ext1 on "))).to_be_visible()
        page.keyboard.press("Escape")
        shared = page.evaluate("""() => {
            const lines = [...document.querySelectorAll('.cross-connects-member-lines line')]
                .filter(line => !line.closest('.cross-connects-member-line-item') && !line.dataset.stub);
            return lines.map(line => {
                const b = line.getBoundingClientRect();
                const hit = document.elementFromPoint((b.left + b.right) / 2, (b.top + b.bottom) / 2);
                return hit?.closest('[data-key]')?.dataset.key ?? null;
            });
        }""")
        self.assertTrue(shared)
        self.assertEqual([key for key in shared if key], [])

    def test_a_cut_line_of_a_lab_with_two_lines_carries_its_badge_clear_of_every_box(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        drawing = self.open_large_class(page, two_on_class1=5)
        page.get_by_role("button", name="Fit", exact=True).click()
        self.settle(page)
        expect(drawing.locator(".cross-connects-member-lines > .cross-connects-badge-disabled")).to_have_count(1)
        expect(drawing.locator(".cross-connects-group > .cross-connects-badge-disabled")).to_have_count(1)
        touching = """() => [...document.querySelectorAll('.cross-connects-member-lines > .cross-connects-badge-disabled')].map(badge => {
            const b = badge.getBoundingClientRect();
            return [...document.querySelectorAll('.cross-connects-group > rect')].filter(r => {
                const o = r.getBoundingClientRect();
                return b.left <= o.right && b.right >= o.left && b.top <= o.bottom && b.bottom >= o.top;
            }).length;
        })"""
        self.assertEqual(page.evaluate(touching), [0])
        for _ in range(3):
            page.get_by_role("button", name="Zoom out", exact=True).click()
        self.settle(page)
        self.assertEqual(page.evaluate(touching), [0])

    def test_a_lab_whose_every_member_line_is_cut_has_one_badge_on_its_box_and_none_on_its_line(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        drawing = self.open_large_class(page)
        page.get_by_role("button", name="Fit", exact=True).click()
        self.settle(page)
        expect(drawing.locator(".cross-connects-group > .cross-connects-badge-disabled")).to_have_count(1)
        expect(drawing.locator(".cross-connects-member-lines > .cross-connects-badge-disabled")).to_have_count(0)
        expect(drawing.locator("line.cross-connects-member-line.disabled")).to_have_count(1)
        found = page.evaluate("""() => {
            const badge = document.querySelector('.cross-connects-group > .cross-connects-badge-disabled');
            const own = badge.parentElement.querySelector(':scope > rect');
            const box = own.getBoundingClientRect();
            const b = badge.getBoundingClientRect();
            const others = [...document.querySelectorAll('.cross-connects-group > rect')].filter(r => r !== own)
                .filter(r => { const o = r.getBoundingClientRect();
                    return b.left < o.right && b.right > o.left && b.top < o.bottom && b.bottom > o.top; });
            return { right: b.left + b.width / 2 > box.left + box.width / 2,
                     onBorder: b.top < box.top + 1 && b.bottom > box.top - 1, overlaps: others.length };
        }""")
        self.assertTrue(found["right"])
        self.assertTrue(found["onBorder"])
        self.assertEqual(found["overlaps"], 0)

    def test_a_fan_lab_whose_every_line_is_cut_has_one_badge_on_its_box_top_at_the_right_and_none_on_its_line(
        self,
    ) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        drawing = self.open_large_class(page, groups=8)
        page.get_by_role("button", name="Fit", exact=True).click()
        self.settle(page)
        self.assertEqual(len(self.bus_geometry(page)["boxes"]), 5)
        expect(drawing.locator(".cross-connects-group > .cross-connects-badge-disabled")).to_have_count(1)
        expect(drawing.locator(".cross-connects-member-lines > .cross-connects-badge-disabled")).to_have_count(0)
        expect(drawing.locator(".cross-connects-badge-disabled")).to_have_count(1)
        found = page.evaluate("""() => {
            const badge = document.querySelector('.cross-connects-group > .cross-connects-badge-disabled');
            const own = badge.parentElement.querySelector(':scope > rect');
            const box = own.getBoundingClientRect();
            const b = badge.getBoundingClientRect();
            const others = [...document.querySelectorAll('.cross-connects-group > rect')].filter(r => r !== own)
                .filter(r => { const o = r.getBoundingClientRect();
                    return b.left < o.right && b.right > o.left && b.top < o.bottom && b.bottom > o.top; });
            return { right: b.left + b.width / 2 > box.left + box.width / 2,
                     onBorder: b.top < box.top + 1 && b.bottom > box.top - 1, overlaps: others.length };
        }""")
        self.assertTrue(found["right"])
        self.assertTrue(found["onBorder"])
        self.assertEqual(found["overlaps"], 0)

    CONTROLS_CLEAR = """() => {
        const rect = el => { const b = el.getBoundingClientRect(); return { l: b.left, r: b.right, t: b.top, b: b.bottom }; };
        const controls = [document.getElementById('cross-connects-viewbar'),
            document.querySelector('#cross-connects-canvas .canvas-controls')].map(rect);
        const items = [...document.querySelectorAll(
            '.cross-connects-group > rect, .cross-connects-uplink, .cross-connects-switch circle.cross-connects-disc')]
            .map(el => ({ name: el.parentElement?.getAttribute('aria-label') ?? el.getAttribute('aria-label'), ...rect(el) }));
        const under = items.filter(i => controls.some(c => i.l < c.r && i.r > c.l && i.t < c.b && i.b > c.t));
        return { items: items.length, under: under.map(i => i.name) };
    }"""

    def assert_controls_are_clear(self, page: Page) -> None:
        """Assert no box, Uplink pill or icon lies under the canvas's controls, after Fit."""
        found = page.evaluate(self.CONTROLS_CLEAR)
        self.assertGreater(found["items"], 2)
        self.assertEqual(found["under"], [])

    def test_fit_leaves_the_zoom_box_and_the_view_toggle_clear_of_a_fan_of_five_labs(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(page, groups=8)
        page.get_by_role("button", name="Fit", exact=True).click()
        self.settle(page)
        self.assert_controls_are_clear(page)

    def test_the_arrow_keys_walk_the_bus_onto_a_stub_and_shift_f10_opens_its_member_lines_menu(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        drawing = self.open_large_class(page)
        drawing.get_by_role("button", name=re.compile("^class1:")).focus()
        page.keyboard.press("ArrowRight")
        expect(drawing.get_by_role("button", name=re.compile("^Uplink VNI 5001"))).to_be_focused()
        page.keyboard.press("ArrowRight")
        key = page.evaluate("document.activeElement.dataset.key")
        self.assertRegex(key, r"^member-line:class1:group\d+:r1:ext\d$")
        self.assertEqual(page.evaluate("document.activeElement.tabIndex"), 0)
        page.keyboard.press("Shift+F10")
        menu = page.get_by_role("menu", name=re.compile(r"^Actions for group\d+'s ext\d on r1$"))
        expect(menu).to_be_visible()
        expect(menu.get_by_role("menuitem", name="Disable", exact=True).or_(
            menu.get_by_role("menuitem", name="Enable", exact=True))).to_be_visible()

    def uplink_marks(self, page: Page, groups: int, uplink: dict[str, Any] | None) -> dict[str, list[str]]:
        """Open `groups` Groups with class1's Uplink overridden by `uplink`; the Uplink's state word and badge texts."""
        drawing = self.open_large_class(page, groups=groups, uplink=uplink)
        expect(drawing.locator(".cross-connects-uplink")).to_have_count(1)
        return {
            "state": drawing.locator(".cross-connects-uplink-state").evaluate_all("els => els.map(e => e.textContent)"),
            "badge": drawing.locator(".cross-connects-uplink .cross-connects-badge-text").evaluate_all(
                "els => els.map(e => e.textContent)"),
        }

    def test_the_uplinks_state_word_and_badge_are_drawn_on_the_bus_as_with_five_labs_or_fewer(self) -> None:
        for uplink, state, badge in (
            (None, "● far end up", []),
            ({"far_end_state": "down", "last_heard_seconds": None}, None, ["DOWN"]),
            ({"disabled": True}, None, ["DISABLED"]),
        ):
            with self.subTest(uplink=uplink):
                page = self.signed_in_as("instructor1", "instructor")
                fan = self.uplink_marks(page, 6, uplink)
                bus = self.uplink_marks(self.signed_in_as("instructor1", "instructor"), 20, uplink)
                self.assertEqual(bus, fan)
                self.assertEqual(bus["badge"], badge)
                if state:
                    self.assertEqual(bus["state"], [state])

    def stub_marks(self, page: Page, group: str) -> dict[str, Any]:
        """The screen geometry of `group`'s member line stubs, its box, its DISABLED badge on a line and every box."""
        return cast(dict[str, Any], page.evaluate("""(group) => {
            const rect = el => { const b = el.getBoundingClientRect(); return { l: b.left, r: b.right, t: b.top, b: b.bottom }; };
            const boxes = [...document.querySelectorAll('.cross-connects-group')].map(g => ({
                name: g.getAttribute('aria-label'), ...rect(g.querySelector(':scope > rect')) }));
            const own = boxes.find(box => box.name.startsWith(group));
            const stubs = [...document.querySelectorAll(`.cross-connects-member-line-item[data-stub-of="${group}"] line`)]
                .map(rect);
            const badges = [...document.querySelectorAll('.cross-connects-member-lines > .cross-connects-badge-disabled')]
                .map(rect);
            return { own, boxes, stubs, badges };
        }""", group))

    def test_each_member_line_of_a_lab_on_the_bus_has_its_own_stub_and_its_own_pointer_target(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        drawing = self.open_large_class(page, two_on_class1=5)
        page.get_by_role("button", name="Fit", exact=True).click()
        self.settle(page)
        marks = self.stub_marks(page, "group05")
        self.assertEqual(len(marks["stubs"]), 2)
        ys = sorted((stub["t"] + stub["b"]) / 2 for stub in marks["stubs"])
        self.assertGreater(ys[1] - ys[0], 4)
        for y in ys:
            self.assertGreater(y, marks["own"]["t"])
            self.assertLess(y, marks["own"]["b"])
        for interface in ("ext1", "ext2"):
            drawing.get_by_role("button", name=re.compile(f"^group05's {interface} ")).click(timeout=3000)
            expect(page.get_by_role("menu", name=f"Actions for group05's {interface} on r1", exact=True)).to_be_visible()
            page.keyboard.press("Escape")

    def test_a_partly_cut_line_on_the_bus_carries_its_badge_against_its_stub_nearer_its_own_lab_than_any_other(
        self,
    ) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(page, two_on_class1=5)
        page.get_by_role("button", name="Fit", exact=True).click()
        for zoom_outs in (0, 3):
            for _ in range(zoom_outs):
                page.get_by_role("button", name="Zoom out", exact=True).click()
            self.settle(page)
            marks = self.stub_marks(page, "group05")
            self.assertEqual(len(marks["badges"]), 1)
            badge = marks["badges"][0]
            centre = ((badge["l"] + badge["r"]) / 2, (badge["t"] + badge["b"]) / 2)
            for box in marks["boxes"]:
                self.assertFalse(
                    badge["l"] <= box["r"] and badge["r"] >= box["l"] and badge["t"] <= box["b"] and badge["b"] >= box["t"],
                    box["name"],
                )
            near = sorted(
                (math.dist(centre, ((b["l"] + b["r"]) / 2, (b["t"] + b["b"]) / 2)), b["name"]) for b in marks["boxes"]
            )
            self.assertTrue(near[0][1].startswith("group05"), near[:2])
            self.assertLess(near[0][0], near[1][0] - 1)
            stub = min(marks["stubs"], key=lambda line: abs((line["t"] + line["b"]) / 2 - centre[1]))
            self.assertLess(abs(centre[0] - stub["l"]), (marks["own"]["r"] - marks["own"]["l"]) / 2)
            self.assertLess(abs(centre[1] - (stub["t"] + stub["b"]) / 2), marks["own"]["b"] - marks["own"]["t"])

    def open_matrix(self, page: Page, groups: int = 20, height: int = 900) -> Locator:
        """Open the large class and switch the canvas to its Matrix; return the Matrix grid."""
        self.open_large_class(page, groups, height=height)
        page.get_by_role("button", name="Matrix", exact=True).click()
        grid = page.get_by_role("grid", name="Cross-connects matrix", exact=True)
        expect(grid).to_be_visible()
        return grid

    def matrix_rows(self, grid: Locator) -> list[str]:
        """The row headers of the Matrix, in order, without its header row."""
        return grid.get_by_role("rowheader").evaluate_all("els => els.map(e => e.textContent.trim())")

    def test_the_matrix_toggle_survives_a_refresh_and_another_choice_and_hides_the_zoom_controls(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        drawing = self.open_large_class(page)
        diagram = page.get_by_role("button", name="Diagram", exact=True)
        matrix = page.get_by_role("button", name="Matrix", exact=True)
        expect(diagram).to_have_attribute("aria-pressed", "true")
        expect(matrix).to_have_attribute("aria-pressed", "false")
        zoom = page.get_by_role("toolbar", name="Cross-connects zoom controls", exact=True)
        expect(zoom).to_be_visible()
        matrix.click()
        grid = page.get_by_role("grid", name="Cross-connects matrix", exact=True)
        expect(grid).to_be_visible()
        expect(matrix).to_have_attribute("aria-pressed", "true")
        expect(zoom).to_be_hidden()
        self.refresh_page(page)
        expect(grid).to_be_visible()
        page.get_by_role("option", name=re.compile("^class2")).click()
        expect(grid).to_be_visible()
        expect(matrix).to_have_attribute("aria-pressed", "true")
        expect(grid.get_by_role("button", name=re.compile("^class2:"))).to_have_attribute("aria-current", "true")
        diagram.click()
        expect(grid).to_be_hidden()
        expect(zoom).to_be_visible()
        expect(drawing.get_by_role("button", name=re.compile("^class2:"))).to_be_visible()

    def test_the_matrix_has_a_row_per_group_a_column_per_cross_connect_and_a_chip_per_interface(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        grid = self.open_matrix(page)
        rows = self.matrix_rows(grid)
        self.assertEqual(len(rows), 20)
        self.assertEqual([r.split(" ")[0] for r in rows], [f"group{n:02d}" for n in range(1, 21)])
        self.assertIn("group04 · ext2 not connected", rows)
        self.assertIn("group20 · ext1 not connected", rows)
        self.assertEqual(rows[0], "group01")
        heads = grid.get_by_role("columnheader")
        self.assertEqual(
            heads.evaluate_all("els => els.map(e => e.textContent.trim())"),
            ["Lab", "class1 (16) ⇄→ 192.0.2.20 ● up", "class2 (3)", "class3 (1)"],
        )
        row1 = grid.get_by_role("row").filter(has=page.get_by_role("rowheader", name="group01", exact=True))
        self.assertEqual(row1.get_by_role("button").evaluate_all("els => els.map(e => e.textContent)"), ["ext1", "ext2"])
        off = grid.get_by_role("button", name="group03 ext1 on class1: disabled", exact=True)
        expect(off).to_have_text("ext1 · Disabled")
        expect(off).to_have_class(re.compile(r"\bdisabled\b"))
        expect(grid.get_by_role("button", name="group05 ext1 on class1: connected", exact=True)).to_have_text("ext1")
        none = grid.get_by_role("row").filter(has=page.get_by_role("rowheader", name=re.compile("^group20")))
        expect(none.get_by_role("button")).to_have_count(0)
        expect(grid.get_by_role("columnheader", name=re.compile("^class1")).get_by_role("button")).to_have_attribute(
            "aria-current", "true"
        )

    def test_only_the_chosen_matrix_header_is_a_menu_button_and_none_is_a_toggle(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        grid = self.open_matrix(page)
        chosen = grid.get_by_role("button", name=re.compile("^class1:"))
        other = grid.get_by_role("button", name=re.compile("^class2:"))
        expect(chosen).to_have_attribute("aria-haspopup", "menu")
        expect(chosen).to_have_attribute("aria-current", "true")
        self.assertIsNone(chosen.get_attribute("aria-pressed"))
        self.assertIsNone(other.get_attribute("aria-haspopup"))
        self.assertIsNone(other.get_attribute("aria-pressed"))
        self.assertIsNone(other.get_attribute("aria-current"))
        other.click()
        expect(other).to_have_attribute("aria-haspopup", "menu")
        expect(other).to_have_attribute("aria-current", "true")
        self.assertIsNone(chosen.get_attribute("aria-haspopup"))
        self.assertIsNone(chosen.get_attribute("aria-current"))

    def test_a_matrix_header_chooses_then_opens_the_menu_and_a_chip_opens_the_lab_menu(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        grid = self.open_matrix(page)
        details = self.details_panel(page)
        grid.get_by_role("button", name=re.compile("^class2:")).click()
        expect(details.get_by_role("heading", name="class2 · Details", exact=True)).to_be_visible()
        expect(page.get_by_role("menu")).to_have_count(0)
        grid.get_by_role("button", name=re.compile("^class2:")).click()
        menu = page.get_by_role("menu", name="Actions for class2", exact=True)
        for label in ("Edit members…", "Add Uplink…", "Remove…"):
            expect(menu.get_by_role("menuitem", name=label, exact=True)).to_be_visible()
        page.keyboard.press("Escape")
        page.get_by_role("button", name="class2 actions…", exact=True).click()
        expect(page.get_by_role("menu", name="Actions for class2", exact=True)).to_be_visible()
        page.keyboard.press("Escape")
        grid.get_by_role("button", name="group03 ext1 on class1: disabled", exact=True).click()
        lab = page.get_by_role("menu", name="Actions for group03 connected to class1", exact=True)
        for label in ("Disconnect", "Enable", "Open Lab"):
            expect(lab.get_by_role("menuitem", name=label, exact=True)).to_be_visible()

    def test_the_matrix_filters_show_their_rows_with_their_counts(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        grid = self.open_matrix(page)
        for name, count in (("All (20)", 20), ("Not connected (5)", 5), ("Disabled (1)", 1)):
            page.get_by_role("button", name=name, exact=True).click()
            expect(page.get_by_role("button", name=name, exact=True)).to_have_attribute("aria-pressed", "true")
            expect(grid.get_by_role("rowheader")).to_have_count(count)
        self.assertEqual(self.matrix_rows(grid), ["group03"])
        page.get_by_role("button", name="Not connected (5)", exact=True).click()
        self.assertEqual(
            [r.split(" ")[0] for r in self.matrix_rows(grid)], ["group04", "group08", "group12", "group16", "group20"]
        )
        self.refresh_page(page)
        expect(grid.get_by_role("rowheader")).to_have_count(5)

    def test_twenty_matrix_rows_show_with_the_panel_collapsed_and_the_header_row_stays_in_view(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(page)
        self.details_panel(page).get_by_role("button", name="Collapse", exact=True).click()
        page.get_by_role("button", name="Matrix", exact=True).click()
        grid = page.get_by_role("grid", name="Cross-connects matrix", exact=True)
        expect(grid).to_be_visible()
        canvas = page.get_by_role("region", name="Cross-connects drawing", exact=True).bounding_box()
        last = grid.get_by_role("rowheader").last.bounding_box()
        first = grid.get_by_role("rowheader").first.bounding_box()
        assert canvas is not None and last is not None and first is not None
        self.assertLessEqual(last["y"] + last["height"], canvas["y"] + canvas["height"] + 1)
        self.assertLessEqual(last["y"] - first["y"], 19 * 29)
        # Short canvas: the table scrolls and its header row stays at the top of the scroller.
        self.details_panel(page).get_by_role("button", name="Expand", exact=True).click()
        page.set_viewport_size({"width": 1440, "height": 600})
        self.settle(page)
        header = grid.get_by_role("columnheader").first
        before = header.bounding_box()
        grid.evaluate("g => { g.parentElement.scrollTop = 10000; }")
        self.settle(page)
        after = header.bounding_box()
        assert before is not None and after is not None
        self.assertLess(abs(after["y"] - before["y"]), 2)

    def test_the_matrix_toolbar_wraps_inside_a_phone_and_clear_of_the_header_row(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.open_large_class(page, width=390, height=844)
        page.get_by_role("button", name="Matrix", exact=True).click()
        self.settle(page)
        found = page.evaluate("""() => {
            const bar = document.getElementById('cross-connects-viewbar');
            const canvas = document.getElementById('cross-connects-canvas').getBoundingClientRect();
            const head = document.querySelector('.cross-connects-matrix-table thead').getBoundingClientRect();
            const buttons = [...bar.querySelectorAll('button')].filter(b => b.getClientRects().length);
            const boxes = buttons.map(b => ({ name: b.textContent, box: b.getBoundingClientRect() }));
            return {
                buttons: boxes.length,
                clipped: boxes.filter(({ box }) => box.left < canvas.left || box.right > canvas.right).map(b => b.name),
                onHeader: boxes.filter(({ box }) => box.bottom > head.top).map(b => b.name),
                canvasRight: canvas.right, overflow: bar.scrollWidth - bar.clientWidth,
            };
        }""")
        self.assertEqual(found["buttons"], 6)
        self.assertEqual(found["clipped"], [])
        self.assertEqual(found["onHeader"], [])
        self.assertLessEqual(found["canvasRight"], 390)
        self.assertEqual(found["overflow"], 0)

    def test_the_cross_connects_controls_are_at_least_24_px_tall_and_wide(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.open_matrix(page)
        for width, height in ((1440, 900), (390, 844)):
            with self.subTest(width=width):
                page.set_viewport_size({"width": width, "height": height})
                self.settle(page)
                for selector in (
                    ".cross-connects-seg button", "#cross-connects-details-toggle",
                    ".cross-connects-matrix-head", ".cross-connects-matrix-chip",
                ):
                    sizes = page.locator(selector).evaluate_all(
                        "els => els.map(e => e.getBoundingClientRect()).map(b => Math.min(b.width, b.height))"
                    )
                    self.assertTrue(sizes, selector)
                    self.assertGreaterEqual(min(sizes), MIN_TARGET_PX, selector)

    def test_the_matrix_is_one_tab_stop_and_arrows_home_end_move_between_headers_and_chips(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        grid = self.open_matrix(page)
        self.assertEqual(grid.locator("button[tabindex='0']").count(), 1)
        self.assertEqual(grid.locator("button:not([tabindex='0'])").evaluate_all("els => els.every(e => e.tabIndex === -1)"), True)
        head1 = grid.get_by_role("button", name=re.compile("^class1:"))
        head1.focus()
        page.keyboard.press("ArrowRight")
        expect(grid.get_by_role("button", name=re.compile("^class2:"))).to_be_focused()
        page.keyboard.press("End")
        expect(grid.get_by_role("button", name=re.compile("^class3:"))).to_be_focused()
        page.keyboard.press("Home")
        expect(head1).to_be_focused()
        page.keyboard.press("ArrowDown")
        expect(grid.get_by_role("button", name="group01 ext1 on class1: connected", exact=True)).to_be_focused()
        page.keyboard.press("ArrowRight")
        expect(grid.get_by_role("button", name="group01 ext2 on class3: connected", exact=True)).to_be_focused()
        page.keyboard.press("Home")
        expect(grid.get_by_role("button", name="group01 ext1 on class1: connected", exact=True)).to_be_focused()
        page.keyboard.press("End")
        expect(grid.get_by_role("button", name="group01 ext2 on class3: connected", exact=True)).to_be_focused()
        page.keyboard.press("ArrowDown")
        expect(grid.get_by_role("button", name="group02 ext1 on class2: connected", exact=True)).to_be_focused()
        page.keyboard.press("ArrowUp")
        expect(grid.get_by_role("button", name="group01 ext1 on class1: connected", exact=True)).to_be_focused()
        page.keyboard.press("ArrowUp")
        expect(head1).to_be_focused()
        self.assertEqual(grid.locator("button[tabindex='0']").count(), 1)
        page.keyboard.press("ArrowDown")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        expect(page.get_by_role("menu", name="Actions for group03 connected to class1", exact=True)).to_be_visible()
        page.keyboard.press("Escape")
        expect(grid.get_by_role("button", name="group03 ext1 on class1: disabled", exact=True)).to_be_focused()
        page.keyboard.press("Tab")
        self.assertFalse(page.evaluate("document.activeElement.closest('[role=grid]') !== null"))

    def test_matrix_headers_and_chips_say_the_lab_the_interface_the_cross_connect_and_its_state(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        grid = self.open_matrix(page)
        names = grid.get_by_role("button").evaluate_all("els => els.map(e => e.getAttribute('aria-label'))")
        self.assertEqual(names[0], "class1: 16 Labs, 1 Uplink; Uplink to 192.0.2.20: far end up")
        self.assertEqual(names[1], "class2: 3 Labs")
        self.assertIn("group03 ext1 on class1: disabled", names)
        self.assertIn("group16 ext1 on class1: connected", names)

    def test_the_new_cross_connect_dialog_calls_only_current_members_members(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_lab(page, "learner3", "bgp-lab")
        self.start_lab(page, "learner4", "transit-isp-lab")
        page.get_by_role("tab", name="Cross-connects", exact=True).click()
        self.not_connected_button(page, "learner3", "Connect to…").click()
        page.get_by_role("menuitem", name="New Cross-connect…", exact=True).click()
        dialog = page.get_by_role("dialog", name="New Cross-connect", exact=True)

        ticked = dialog.get_by_role("row").filter(has_text="learner3")
        free = dialog.get_by_role("row").filter(has_text="learner4")
        expect(ticked).to_contain_text("connecting")
        expect(free).not_to_contain_text("member")
        expect(free).to_contain_text("—")
        expect(ticked).not_to_contain_text("member")
        free.get_by_role("checkbox").check()
        expect(free).to_contain_text("connecting")

    def test_a_refused_name_marks_the_name_field_and_is_read_with_it(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_lab(page, "learner3", "bgp-lab")
        page.get_by_role("tab", name="Cross-connects", exact=True).click()
        self.not_connected_button(page, "learner3", "Connect to…").click()
        page.get_by_role("menuitem", name="New Cross-connect…", exact=True).click()
        dialog = page.get_by_role("dialog", name="New Cross-connect", exact=True)
        name = dialog.get_by_role("textbox", name="Cross-connect name", exact=True)

        name.fill("Bad Name")

        expect(name).to_have_attribute("aria-invalid", "true")
        expect(name).to_have_accessible_description(re.compile("^Cross-connect name 'Bad Name'"))
        name.fill("class9")
        expect(name).not_to_have_attribute("aria-invalid", "true")

    def test_typing_replaces_a_name_suggested_while_the_field_has_focus(self) -> None:
        """The suggestion comes after the dialog opens, so it may land just before the first key."""
        page = self.signed_in_as("instructor1", "instructor")
        self.start_lab(page, "learner3", "bgp-lab")
        page.get_by_role("tab", name="Cross-connects", exact=True).click()
        self.not_connected_button(page, "learner3", "Connect to…").click()
        page.get_by_role("menuitem", name="New Cross-connect…", exact=True).click()
        name = page.get_by_role("textbox", name="Cross-connect name", exact=True)
        expect(name).to_be_focused()
        expect(name).to_have_value("class1")

        page.keyboard.type("evening")

        expect(name).to_have_value("evening")

    def test_pressing_connect_after_a_refused_name_keeps_the_names_reason_and_the_field_marked(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_lab(page, "learner3", "bgp-lab")
        page.get_by_role("tab", name="Cross-connects", exact=True).click()
        page.locator("#cross-connects-new").click()
        dialog = page.get_by_role("dialog", name="New Cross-connect", exact=True)
        name = dialog.get_by_role("textbox", name="Cross-connect name", exact=True)
        name.fill("Class 1")
        dialog.get_by_role("checkbox", name="learner3 r1-eth1", exact=True).check()
        expect(name).to_have_attribute("aria-invalid", "true")
        reason = page.locator("#membership-error")
        expect(reason).to_contain_text("Cross-connect name 'Class 1'")
        wording = reason.inner_text()

        dialog.get_by_role("button", name="Make Cross-connect", exact=True).click()

        expect(reason).to_have_text(wording)
        expect(name).to_have_attribute("aria-invalid", "true")
        expect(name).to_have_accessible_description(re.compile("^Cross-connect name 'Class 1'"))
        expect(dialog).to_be_visible()

    def test_the_dialog_joins_a_labs_addresses_on_one_line_under_its_name_and_shows_no_as(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        page.set_viewport_size({"width": 1280, "height": 900})
        self.dual_stack(page)
        self.start_lab(page, "learner3", "bgp-lab")
        page.get_by_role("tab", name="Cross-connects", exact=True).click()
        self.not_connected_button(page, "learner3", "Connect to…").click()
        page.get_by_role("menuitem", name="New Cross-connect…", exact=True).click()
        dialog = page.get_by_role("dialog", name="New Cross-connect", exact=True)
        row = dialog.get_by_role("row").filter(has_text="learner3")
        expect(row).to_contain_text("learner3 r1-eth1")
        expect(row).to_contain_text(self.DUAL_STACK)

        self.assertEqual(
            dialog.get_by_role("columnheader").evaluate_all("els => els.map(e => e.textContent.trim())"),
            ["Include", "Lab / Interface", "Status"],
        )
        expect(dialog.get_by_text("AS", exact=True)).to_have_count(0)
        expect(dialog.get_by_text("65003")).to_have_count(0)
        lines = row.locator(".cross-connect-address-line")
        self.assertEqual(lines.count(), 1)
        self.assertRegex(lines.inner_text(), r"^\S+/\d+\s·\s" + re.escape(self.DUAL_STACK) + "$")
        self.assertTrue(row.get_by_role("rowheader").evaluate("el => el.scrollWidth <= el.clientWidth"))
        # The row is the name and one line of addresses (two lines when a narrow dialog breaks it after a colon).
        self.assertLess(row.bounding_box()["height"], 72)
        label = row.get_by_text("learner3 r1-eth1").bounding_box()
        self.assertGreater(lines.bounding_box()["y"], label["y"])
        header = dialog.get_by_role("columnheader", name="Include", exact=True)
        self.assertTrue(header.evaluate("el => el.scrollWidth <= el.clientWidth"))
        self.assertLess(header.bounding_box()["width"], 64)

    def test_the_footer_shows_no_topology_controls_on_the_page(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        self.open_drawing(page)

        expect(page.locator("#topology-canvas-controls")).not_to_be_visible()
        expect(page.get_by_role("button", name="Auto-Arrange Nodes (unpins every node)")).to_have_count(0)

    def test_the_details_table_fits_a_laptop_with_dual_stack_addresses_in_view(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        page.set_viewport_size({"width": 1280, "height": 900})
        self.dual_stack(page)
        self.start_and_join(page)
        self.open_drawing(page)
        details = self.details_panel(page)
        table = details.get_by_role("table")
        expect(table.get_by_role("columnheader", name="Addresses", exact=True)).to_be_visible()

        scroller = details.locator(".cross-connects-table-scroll")
        self.assertTrue(scroller.evaluate("el => el.scrollWidth <= el.clientWidth"))
        self.assertEqual(details.get_by_role("region", name=re.compile("scrolls sideways")).count(), 0)
        panel = details.bounding_box()
        last_header = table.get_by_role("columnheader", name="Addresses", exact=True).bounding_box()
        assert panel is not None and last_header is not None
        self.assertLessEqual(last_header["x"] + last_header["width"], panel["x"] + panel["width"])
        first = table.get_by_role("row").nth(1).get_by_role("cell").nth(2)
        self.assertIn(self.DUAL_STACK, first.inner_text())

    NAME_SIZES = """() => [...document.querySelectorAll('.cross-connects-name')].map(el => {
        const box = el.getBoundingClientRect();
        const switchCircle = el.closest('.cross-connects-switch')?.querySelector('circle')?.getBoundingClientRect();
        return { name: el.textContent, height: box.height, clear: switchCircle ? box.top >= switchCircle.bottom - 1 : true };
    })"""

    def test_names_stay_at_least_11_px_on_screen_when_fit_zooms_out(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        page.set_viewport_size({"width": 1280, "height": 900})
        self.start_and_join(page)
        members = [
            {"key": self.start_lab(page, group, example), "node": "r1", "interface": "r1-eth1"}
            for group, example in (("learner3", "bgp-lab"), ("learner4", "transit-isp-lab"))
        ]
        flags = page.request.post(
            self.base_url + "/api/admin/cross-connects/preview",
            data={"name": "wan", "members": members, "create": True},
        ).json()["duplicates"]
        page.request.post(
            self.base_url + "/api/admin/cross-connects",
            data={"name": "wan", "members": members, "confirm": True, "seen_duplicates": flags},
        )
        drawing = self.open_drawing(page)
        # The first Cross-connect is chosen on open; choose the new one in the list.
        page.get_by_role("option", name=re.compile("^wan")).click()
        expect(drawing.get_by_role("button", name=re.compile("^wan:"))).to_be_visible(timeout=15000)
        page.get_by_role("button", name="Fit", exact=True).click()
        self.settle(page)

        sizes = page.evaluate(self.NAME_SIZES)
        self.assertTrue(sizes)
        for size in sizes:
            self.assertGreaterEqual(size["height"], 11, size["name"])
            self.assertTrue(size["clear"], size["name"])

    def test_a_small_class_fits_with_group_names_readable_on_a_laptop(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        page.set_viewport_size({"width": 1280, "height": 900})
        self.start_and_join(page)
        # The test server runs no tunnel, so the keepalive is neither started nor stopped.
        for method in ("_start_keepalive", "_stop_keepalive"):
            keepalive = patch.object(registry.cross_connects, method)
            keepalive.start()
            self.addCleanup(keepalive.stop)
        uplink = page.request.post(
            self.base_url + "/api/admin/cross-connects/class1/uplinks",
            data={"kind": "server", "far_end": "192.0.2.2", "vni": 4242},
        )
        self.assertTrue(uplink.ok)
        drawing = self.open_drawing(page)
        expect(drawing.get_by_role("button", name=re.compile("^learner1:"))).to_be_visible()

        page.get_by_role("button", name="Fit", exact=True).click()
        self.settle(page)
        for name in ("learner1", "learner2"):
            box = drawing.get_by_text(name, exact=True).bounding_box()
            assert box is not None
            self.assertGreaterEqual(box["height"], 12, name)

    # A word is broken when one of its text runs spans two lines; an address may fall on several lines.
    WORDS_BROKEN = """el => {
        const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
        const range = document.createRange();
        for (let node = walker.nextNode(); node; node = walker.nextNode()) {
            if (!node.textContent.trim()) continue;
            range.selectNodeContents(node);
            if (range.getClientRects().length > 1) return true;
        }
        return false;
    }"""

    def test_on_a_phone_the_details_table_never_breaks_a_word_and_the_page_does_not_scroll_sideways(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        page.set_viewport_size({"width": 375, "height": 800})
        self.start_and_join(page)
        self.open_drawing(page)
        details = self.details_panel(page)
        table = details.get_by_role("table")
        expect(table.get_by_role("columnheader", name="Interface", exact=True)).to_be_visible()

        for role in ("columnheader", "rowheader", "cell"):
            for cell in table.get_by_role(role).all():
                self.assertFalse(cell.evaluate(self.WORDS_BROKEN), cell.inner_text())
        self.assertLessEqual(
            page.evaluate("() => document.documentElement.scrollWidth"),
            page.evaluate("() => document.documentElement.clientWidth"),
        )
        # The table is wider than the panel, so it scrolls in its own labelled keyboard stop.
        scroller = details.get_by_role("region", name="class1 members, scrolls sideways", exact=True)
        scroller.focus()
        expect(scroller).to_be_focused()


    def start_lab(self, page: Page, group: str, example: str) -> str:
        """Start a Group's Lab by the API and return its key."""
        result = page.request.post(self.base_url + "/api/labs", data={"group": group, "example_id": example})
        self.assertTrue(result.ok)
        return result.json()["key"]

    def test_a_menu_opened_by_click_and_by_shift_f10_shows_its_detail_line(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        switch = drawing.get_by_role("button", name=re.compile("^class1:"))

        switch.click()
        menu = page.get_by_role("menu", name="Actions for class1", exact=True)
        expect(menu).to_be_visible()
        expect(menu).to_contain_text("class1: 2 Labs")
        expect(menu.get_by_role("menuitem", name="Edit members…", exact=True)).to_be_visible()
        expect(menu.get_by_role("menuitem", name="Remove…", exact=True)).to_be_visible()
        page.keyboard.press("Escape")
        expect(menu).to_be_hidden()
        expect(switch).to_be_focused()

        page.keyboard.press("Shift+F10")
        expect(menu).to_be_visible()
        expect(menu).to_contain_text("class1: 2 Labs")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Escape")
        expect(switch).to_be_focused()

    def test_a_one_lab_cross_connect_is_made_from_new_cross_connect(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_lab(page, "learner3", "bgp-lab")
        page.get_by_role("tab", name="Cross-connects", exact=True).click()
        drawing = page.get_by_role("region", name="Cross-connects drawing", exact=True)
        expect(page.locator("#cross-connects-unconnected-list")).to_contain_text("learner3")

        self.not_connected_button(page, "learner3", "Connect to…").click()
        page.get_by_role("menuitem", name="New Cross-connect…", exact=True).click()
        dialog = page.get_by_role("dialog", name="New Cross-connect", exact=True)
        expect(dialog.get_by_role("columnheader", name="Lab / Interface", exact=True)).to_be_visible()
        expect(dialog.get_by_role("checkbox", name=re.compile("^learner3 "))).to_be_checked()
        confirm = dialog.get_by_role("button", name="Make Cross-connect", exact=True)
        expect(confirm).to_be_enabled()
        confirm.click()

        expect(dialog).to_be_hidden()
        expect(page.get_by_role("status").filter(has_text="Made Cross-connect")).to_be_visible()
        expect(drawing.get_by_role("button", name=re.compile("^class1: 1 Lab"))).to_be_visible(timeout=15000)

    def open_dialog_on_large_class(
        self, page: Page, editing: str | None = "class1", height: int = 900, two_on_class1: int | None = 5
    ) -> Locator:
        """Open the membership dialog of `editing` (or a new Cross-connect) on the large class; return the dialog.

        The duplicate check is answered with no duplicates, as the fake Labs are not the server's.
        """
        page.route(
            "**/api/admin/cross-connects/preview",
            lambda route: route.fulfill(json={"name": editing or "class4", "duplicates": [], "members": []}),
        )
        drawing = self.open_large_class(page, height=height, two_on_class1=two_on_class1)
        if editing:
            self.item_menu(page, drawing, editing).get_by_role("menuitem", name="Edit members…", exact=True).click()
            return page.get_by_role("dialog", name=f"Members of {editing}", exact=True)
        page.locator("#cross-connects-new").click()
        return page.get_by_role("dialog", name="New Cross-connect", exact=True)

    def lab_box(self, dialog: Locator, group: str) -> Locator:
        """The checkbox of a Lab row that ticks all its free External Interfaces."""
        return dialog.get_by_role("checkbox", name=f"{group}, all free External Interfaces", exact=True)

    def test_ticking_a_lab_ticks_all_its_free_interfaces_and_save_sends_them(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        sent: list[dict[str, Any]] = []

        def put(route: Any) -> None:
            sent.append(route.request.post_data_json)
            route.fulfill(json={"name": "class1", "members": []})

        page.route("**/api/admin/cross-connects/class1/members", put)
        dialog = self.open_dialog_on_large_class(page)
        lab = self.lab_box(dialog, "group05")
        row = dialog.get_by_role("row").filter(has_text="group05")
        expect(row.first).to_contain_text("2 Interfaces")
        expect(lab).to_be_checked()

        lab.uncheck()
        dialog.get_by_role("button", name="group05", exact=False).click()
        expect(dialog.get_by_role("checkbox", name="group05 ext1", exact=True)).not_to_be_checked()
        expect(dialog.get_by_role("checkbox", name="group05 ext2", exact=True)).not_to_be_checked()
        lab.check()
        expect(dialog.get_by_role("checkbox", name="group05 ext1", exact=True)).to_be_checked()
        expect(dialog.get_by_role("checkbox", name="group05 ext2", exact=True)).to_be_checked()

        dialog.get_by_role("button", name="Save members", exact=True).click()
        expect(dialog).to_be_hidden()
        keys = [(m["key"], m["interface"]) for m in sent[0]["members"]]
        self.assertIn(("fake-05", "ext1"), keys)
        self.assertIn(("fake-05", "ext2"), keys)

    def test_a_lab_with_one_interface_unticked_reads_one_of_two_interfaces_and_mixed(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        dialog = self.open_dialog_on_large_class(page)
        lab = self.lab_box(dialog, "group05")
        toggle = dialog.get_by_role("button", name=re.compile("group05"))
        expect(toggle).to_have_attribute("aria-expanded", "false")
        toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "true")

        dialog.get_by_role("checkbox", name="group05 ext2", exact=True).uncheck()

        expect(dialog.get_by_role("row").filter(has_text="group05").first).to_contain_text("1/2 Interfaces")
        self.assertTrue(lab.evaluate("el => el.indeterminate"))
        self.assertFalse(lab.is_checked())

    def test_filtering_finds_a_lab_on_another_cross_connect_and_opens_the_folded_row(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        dialog = self.open_dialog_on_large_class(page, editing=None)
        folded = dialog.get_by_role("button", name=re.compile(r"Lab(s)? only on other Cross-connects"))
        expect(folded).to_have_attribute("aria-expanded", "false")
        expect(dialog.get_by_role("row").filter(has_text="group02")).to_have_count(0)

        dialog.get_by_role("searchbox", name="Filter Labs and Interfaces", exact=True).fill("group02")

        expect(dialog.get_by_role("button", name="1 Lab only on other Cross-connects", exact=True)).to_have_attribute(
            "aria-expanded", "true")
        row = dialog.get_by_role("row").filter(has_text="group02")
        expect(row).to_contain_text("on class2")
        expect(row.get_by_role("checkbox")).to_be_disabled()
        expect(dialog.get_by_role("row").filter(has_text="group07")).to_have_count(0)

    def test_a_lab_with_every_interface_on_other_cross_connects_reads_its_total_never_zero(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        dialog = self.open_dialog_on_large_class(page, editing=None)
        dialog.get_by_role("searchbox", name="Filter Labs and Interfaces", exact=True).fill("group01")
        row = dialog.get_by_role("row").filter(has_text="group01")
        expect(row.first).to_contain_text("2 Interfaces")
        expect(row.first).not_to_contain_text("0 Interfaces")

    def test_the_folded_row_is_held_open_and_disabled_while_the_filter_has_text_then_gives_back_the_choice(
        self,
    ) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        dialog = self.open_dialog_on_large_class(page, editing=None)
        folded = dialog.get_by_role("button", name=re.compile(r"Labs? only on other Cross-connects"))
        search = dialog.get_by_role("searchbox", name="Filter Labs and Interfaces", exact=True)
        expect(folded).to_have_attribute("aria-expanded", "false")
        expect(folded).to_be_enabled()
        search.fill("group02")
        folded = dialog.get_by_role("button", name=re.compile(r"Labs? only on other Cross-connects"))
        expect(folded).to_have_attribute("aria-expanded", "true")
        expect(folded).to_be_disabled()
        search.fill("")
        folded = dialog.get_by_role("button", name=re.compile(r"Labs? only on other Cross-connects"))
        expect(folded).to_have_attribute("aria-expanded", "false")
        expect(folded).to_be_enabled()
        folded.click()
        expect(folded).to_have_attribute("aria-expanded", "true")
        search.fill("group02")
        search.fill("")
        folded = dialog.get_by_role("button", name=re.compile(r"Labs? only on other Cross-connects"))
        expect(folded).to_have_attribute("aria-expanded", "true")

    def test_the_folded_rows_button_controls_the_rows_it_opens(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        dialog = self.open_dialog_on_large_class(page, editing=None)
        folded = dialog.get_by_role("button", name=re.compile(r"Labs? only on other Cross-connects"))
        self.assertIsNone(folded.get_attribute("aria-controls"))
        folded.click()
        controls = folded.get_attribute("aria-controls")
        assert controls
        ids = controls.split()
        self.assertTrue(ids)
        for id_ in ids:
            expect(page.locator(f"[id='{id_}']")).to_have_count(1)

    def test_the_filter_matches_an_address_and_show_ticked_only_hides_untouched_labs(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        dialog = self.open_dialog_on_large_class(page, editing="class1")
        dialog.get_by_role("searchbox", name="Filter Labs and Interfaces", exact=True).fill("10.1.20.1/24")
        expect(dialog.get_by_role("row").filter(has_text="group20")).to_have_count(1)
        expect(dialog.get_by_role("row").filter(has_text="group19")).to_have_count(0)
        dialog.get_by_role("searchbox", name="Filter Labs and Interfaces", exact=True).fill("")
        expect(dialog.get_by_role("row").filter(has_text="group20")).to_have_count(1)

        dialog.get_by_role("checkbox", name="Show ticked only", exact=True).check()

        expect(dialog.get_by_role("row").filter(has_text="group20")).to_have_count(0)
        expect(dialog.get_by_role("row").filter(has_text="group19")).to_have_count(1)

    def test_the_summary_counts_ticked_interfaces_and_labs_and_who_is_joining_or_leaving(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        dialog = self.open_dialog_on_large_class(page, editing="class1", two_on_class1=None)
        summary = dialog.locator("#membership-summary")
        expect(summary).to_have_text("16 Interfaces from 16 Labs ticked · 0 joining, 0 leaving")

        dialog.get_by_role("checkbox", name="group20 ext1", exact=True).check()
        dialog.get_by_role("checkbox", name="group06 ext1", exact=True).uncheck()
        expect(summary).to_have_text("16 Interfaces from 16 Labs ticked · 1 joining, 1 leaving")

        dialog.get_by_role("button", name=re.compile("group04")).click()
        dialog.get_by_role("checkbox", name="group04 ext2", exact=True).check()
        expect(summary).to_have_text("17 Interfaces from 16 Labs ticked · 2 joining, 1 leaving")

        page.locator("#membership-cancel").click()
        self.item_menu(page, page.get_by_role("region", name="Cross-connects drawing", exact=True), "class1")
        page.keyboard.press("Escape")
        page.locator("#cross-connects-new").click()
        expect(page.locator("#membership-summary")).to_have_text("0 Interfaces from 0 Labs ticked")

    def test_the_dialog_controls_and_headers_stay_in_view_while_only_the_rows_scroll(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        dialog = self.open_dialog_on_large_class(page, editing="class1", height=700)
        controls = [
            dialog.locator("#membership-name-fixed"),
            dialog.get_by_role("searchbox", name="Filter Labs and Interfaces", exact=True),
            dialog.get_by_role("checkbox", name="Show ticked only", exact=True),
            dialog.locator("#membership-summary"),
            dialog.get_by_role("columnheader", name="Lab / Interface", exact=True),
        ]
        expect(dialog.locator("#membership-review")).to_be_hidden()
        self.wait_for_dialog_to_settle(page, dialog)
        before = [cast(Any, control.bounding_box()) for control in controls]
        last = dialog.get_by_role("row").filter(has_text="group20")
        scroller = page.locator("#membership-table")
        self.assertGreater(scroller.evaluate("el => el.scrollHeight - el.clientHeight"), 50)

        scroller.evaluate("el => { el.scrollTop = el.scrollHeight; }")

        expect(last).to_be_in_viewport()
        after = [cast(Any, control.bounding_box()) for control in controls]
        for was, now, control in zip(before, after, controls):
            self.assertEqual(was["y"], now["y"], control)
        for control in controls:
            expect(control).to_be_in_viewport()
        confirm = dialog.get_by_role("button", name="Save members", exact=True)
        expect(confirm).to_be_in_viewport()

    def test_edit_members_adds_a_lab_with_a_live_duplicate_shown_and_confirmed(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        keys = [self.start_lab(page, "learner1", "ospf-lab"), self.start_lab(page, "learner3", "bgp-lab")]
        self.start_lab(page, "learner2", "static-lab")
        created = page.request.post(
            self.base_url + "/api/admin/cross-connects",
            data={"name": "class1", "members": [{"key": key, "node": "r1", "interface": "r1-eth1"} for key in keys]},
        )
        self.assertTrue(created.ok)
        page.get_by_role("tab", name="Cross-connects", exact=True).click()
        drawing = page.get_by_role("region", name="Cross-connects drawing", exact=True)
        drawing.get_by_role("button", name=re.compile("^class1:")).click()
        page.get_by_role("menuitem", name="Edit members…", exact=True).click()

        dialog = page.get_by_role("dialog", name="Members of class1", exact=True)
        confirm = dialog.get_by_role("button", name="Save members", exact=True)
        expect(confirm).to_be_enabled()
        dialog.get_by_role("checkbox", name=re.compile("^learner2 ")).check()
        expect(dialog.get_by_role("status")).to_contain_text("address 10.77.0.1")
        expect(dialog.get_by_role("cell", name="duplicate", exact=True).first).to_be_visible()
        duplicated = dialog.get_by_role("button", name="Connect despite duplicates", exact=True)
        expect(duplicated).to_be_enabled()
        duplicated.click()

        expect(dialog).to_be_hidden()
        expect(drawing.get_by_role("button", name=re.compile("^class1: 3 Labs"))).to_be_visible(timeout=15000)

    def test_disconnect_a_member_and_remove_after_the_red_confirmation(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)

        drawing.get_by_role("button", name=re.compile("^learner2's r1-eth1")).click()
        menu = page.get_by_role("menu")
        expect(menu).to_contain_text("learner2's r1-eth1")
        expect(menu.get_by_role("menuitem", name="Open Lab", exact=True)).to_be_visible()
        menu.get_by_role("menuitem", name="Disconnect", exact=True).click()
        expect(page.get_by_role("status").filter(has_text="Disconnected learner2 r1-eth1 from class1")).to_be_visible()
        expect(drawing.get_by_role("button", name=re.compile("^class1: 1 Lab"))).to_be_visible(timeout=15000)

        drawing.get_by_role("button", name=re.compile("^class1:")).click()
        page.get_by_role("menuitem", name="Remove…", exact=True).click()
        confirm = page.get_by_role("dialog", name="Remove Cross-connect class1?", exact=True)
        expect(confirm.get_by_role("button", name="Remove", exact=True)).to_have_class(re.compile("btn-danger"))
        confirm.get_by_role("button", name="Remove", exact=True).click()
        expect(page.get_by_role("status").filter(has_text="Removed class1")).to_be_visible()
        expect(drawing.get_by_role("button", name=re.compile("^class1:"))).to_have_count(0, timeout=15000)

    def test_disconnecting_the_last_lab_asks_first_when_the_cross_connect_has_an_uplink(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"):
            added = page.request.post(self.base_url + "/api/admin/cross-connects/class1/uplinks",
                                      data={"kind": "server", "far_end": "192.0.2.2", "vni": 4242})
            self.assertTrue(added.ok, added.text())

            # Not the last Lab: no question.
            drawing.get_by_role("button", name=re.compile("^learner2's r1-eth1")).click()
            page.get_by_role("menu").get_by_role("menuitem", name="Disconnect", exact=True).click()
            expect(drawing.get_by_role("button", name=re.compile("^class1: 1 Lab"))).to_be_visible(timeout=15000)

            drawing.get_by_role("button", name=re.compile("^learner1's r1-eth1")).click()
            page.get_by_role("menu").get_by_role("menuitem", name="Disconnect", exact=True).click()
            confirm = page.get_by_role("dialog", name="Disconnect the last Lab from class1?", exact=True)
            expect(confirm).to_contain_text("Its Uplink is removed too.")
            confirm.get_by_role("button", name="Cancel", exact=True).click()
            expect(drawing.get_by_role("button", name=re.compile("^class1: 1 Lab"))).to_be_visible()
            self.assertIn(4242, registry.cross_connects.uplinks[CrossConnectName("class1")])

            drawing.get_by_role("button", name=re.compile("^learner1's r1-eth1")).click()
            page.get_by_role("menu").get_by_role("menuitem", name="Disconnect", exact=True).click()
            confirm.get_by_role("button", name="Disconnect", exact=True).click()
            expect(drawing.get_by_role("button", name=re.compile("^class1:"))).to_have_count(0, timeout=15000)

    def test_group_details_gives_one_line_per_external_interface_with_its_cross_connect_as_a_link(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        self.start_lab(page, "learner3", "bgp-lab")
        page.reload()

        # The details' scroll region: the section and this region share the heading, so only this one is scoped.
        details = page.locator("#overview-group-details-body")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        expect(details.get_by_text("External Interface r1-eth1 · connected to class1", exact=True)).to_be_visible()
        expect(details.get_by_role("button", name="class1", exact=True)).to_be_visible()

        page.get_by_role("button", name="Inspect Group learner3", exact=True).click()
        expect(details.get_by_text("External Interface r1-eth1 · not connected", exact=True)).to_be_visible()

    def test_the_overview_cross_connect_column_says_not_connected_for_a_lab_on_none(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        self.start_lab(page, "learner3", "bgp-lab")
        page.reload()

        expect(page.locator('#overview-group-list .group-summary[data-group-name="learner1"] .summary-cross-connect')
               .get_by_role("button", name="class1", exact=True)).to_be_visible()
        expect(page.locator('#overview-group-list .group-summary[data-group-name="learner3"] .summary-cross-connect')
               ).to_have_text("not connected")

    def test_the_instructors_marker_names_its_cross_connect_and_its_menu_opens_the_page_focused(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        page.reload()
        self.select_group(page, "learner1")

        marker = page.get_by_role("button", name="r1-eth1 on r1: Connected to Cross-connect class1. It has carrier; the far end is up.", exact=True)
        expect(marker.locator(".external-marker-text tspan")).to_have_text(["Cross-connect class1", "link up", "far end up"])
        marker.locator(".external-marker").click()
        menu = page.get_by_role("menu", name="External Interface actions", exact=True)
        expect(menu).to_be_visible()
        expect(menu.get_by_role("menuitem", name="Packet Capture", exact=True)).to_be_visible()
        menu.get_by_role("menuitem", name="Open Cross-connects", exact=True).click()

        drawing = page.get_by_role("region", name="Cross-connects drawing", exact=True)
        expect(drawing.get_by_role("button", name=re.compile("^class1:"))).to_be_focused()

    def test_the_outside_menu_moves_between_its_items_by_arrow_keys_and_escape_returns_to_the_marker(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        page.reload()
        self.select_group(page, "learner1")

        marker = page.get_by_role("button", name="r1-eth1 on r1: Connected to Cross-connect class1. It has carrier; the far end is up.", exact=True)
        marker.focus()
        page.keyboard.press("Enter")
        menu = page.get_by_role("menu", name="External Interface actions", exact=True)
        expect(menu).to_be_visible()
        packet = menu.get_by_role("menuitem", name="Packet Capture", exact=True)
        cross_connects = menu.get_by_role("menuitem", name="Open Cross-connects", exact=True)
        # Opened from the keyboard, the first item has focus; the arrow keys, Home and End move between items.
        expect(packet).to_be_focused()
        page.keyboard.press("ArrowDown")
        expect(cross_connects).to_be_focused()
        page.keyboard.press("ArrowDown")
        expect(packet).to_be_focused()
        page.keyboard.press("ArrowUp")
        expect(cross_connects).to_be_focused()
        page.keyboard.press("Home")
        expect(packet).to_be_focused()
        page.keyboard.press("End")
        expect(cross_connects).to_be_focused()
        page.keyboard.press("Escape")
        expect(menu).to_be_hidden()
        expect(marker).to_be_focused()

    def test_a_learners_marker_names_its_cross_connect_but_never_its_groups_and_its_page_never_asks_for_the_listing(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        requests: list[str] = []
        learner = self.learner_page("learner1", requests)

        joined = learner.get_by_role("button", name="r1-eth1 on r1: Connected to Cross-connect class1. It has carrier; the far end is up.", exact=True)
        expect(joined.locator(".external-marker-text tspan")).to_have_text(["Cross-connect class1", "link up", "far end up"])
        expect(learner.get_by_role("menu", name="External Interface actions", exact=True)).to_be_hidden()
        expect(joined.locator(".external-marker-text tspan").first).to_have_text("Cross-connect class1")
        expect(learner.locator("body")).not_to_contain_text("learner2")
        self.assertFalse(any("/admin/cross-connects" in url for url in requests), requests)

    def test_a_learners_marker_turns_connected_live_without_a_reload(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        members = self.start_pair(page)
        learner = self.learner_page("learner1")
        unjoined = learner.get_by_role("button", name="r1-eth1 on r1: Not connected to a Cross-connect. No carrier.", exact=True)
        expect(unjoined).to_be_visible()
        learner.evaluate("() => { window.__sameDocument = true; }")

        self.join(page, members)

        joined = learner.get_by_role("button", name="r1-eth1 on r1: Connected to Cross-connect class1. It has carrier; the far end is up.", exact=True)
        expect(joined.locator(".external-marker-text tspan")).to_have_text(["Cross-connect class1", "link up", "far end up"])
        self.assertTrue(learner.evaluate("() => window.__sameDocument === true"))

    def test_remove_disconnects_every_member_and_each_learner_marker_turns_not_connected_live(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        learner1 = self.learner_page("learner1")
        learner2 = self.learner_page("learner2")
        learner1.evaluate("() => { window.__sameDocument = true; }")
        learner2.evaluate("() => { window.__sameDocument = true; }")
        expect(learner1.get_by_role(
            "button", name="r1-eth1 on r1: Connected to Cross-connect class1. It has carrier; the far end is up.", exact=True)).to_be_visible()
        expect(learner2.get_by_role(
            "button", name="r1-eth1 on r1: Connected to Cross-connect class1. It has carrier; the far end is up.", exact=True)).to_be_visible()

        drawing = self.open_drawing(page)
        self.item_menu(page, drawing, "class1").get_by_role("menuitem", name="Remove…", exact=True).click()
        dialog = page.locator("#confirm-modal")
        expect(page.locator("#confirm-modal-title")).to_have_text("Remove Cross-connect class1?")
        expect(page.locator("#confirm-modal-message")).to_have_text(
            "This disconnects 2 Labs from class1. Their External Interfaces lose carrier."
        )
        page.locator("#confirm-ok").click()
        expect(dialog).to_be_hidden()

        expect(drawing.get_by_role("button", name=re.compile("^class1:"))).to_have_count(0, timeout=15000)
        expect(page.locator("#cross-connects-status")).to_contain_text("Removed class1; 2 Labs disconnected")
        for learner in (learner1, learner2):
            expect(learner.get_by_role(
                "button", name="r1-eth1 on r1: Not connected to a Cross-connect. No carrier.", exact=True)).to_be_visible()
            self.assertTrue(learner.evaluate("() => window.__sameDocument === true"))
        self.assertEqual(registry.cross_connects.members, {})

    def test_a_server_uplink_is_added_from_the_menu_drawn_and_removed_after_its_confirmation(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        # The test server runs no tunnel: the keepalive is not started, and the
        # Uplink's device and firewall rules are the root namespace's fakes.
        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"):
            menu = self.item_menu(page, drawing, "class1")
            # A disabled item's name carries its reason, so it is matched by its label alone.
            expect(menu.get_by_role("menuitem", name="Remove Uplink", exact=True)).to_have_count(0)
            menu.get_by_role("menuitem", name="Add Uplink…", exact=True).click()

            dialog = page.locator("#uplink-modal")
            expect(dialog).to_be_visible()
            expect(page.locator("#uplink-modal-title")).to_have_text("Add VXLAN Uplink to class1")
            page.get_by_role("radio", name="Another Mininet-IPLab server", exact=True).check()
            page.get_by_role("textbox", name="Far end address", exact=True).fill("192.0.2.2")
            page.get_by_role("spinbutton", name="VNI", exact=True).fill("4242")
            expect(page.locator("#uplink-values")).to_contain_text("1450")
            with page.expect_request(
                lambda request: request.method == "POST"
                and request.url.endswith("/admin/cross-connects/class1/uplinks")
            ) as request:
                page.locator("#uplink-confirm").click()
            self.assertEqual(request.value.post_data_json, {
                "kind": "server", "far_end": "192.0.2.2", "vni": 4242, "port": 4789, "mtu": None,
                "pass_dhcp_ra": False,
            })

            expect(dialog).to_be_hidden()
            port = drawing.get_by_role("button", name=re.compile(r"^Uplink VNI 4242 → 192\.0\.2\.2"))
            expect(port).to_be_visible()
            expect(page.locator("#cross-connects-status")).to_contain_text("Added a VXLAN Uplink to class1")
            self.assertEqual(registry.cross_connects.uplinks[CrossConnectName("class1")][Vni(4242)].far_end.address, "192.0.2.2")

            # The Cross-connect's own menu keeps offering Add Uplink…; Remove Uplink is on the Uplink's.
            menu = self.item_menu(page, drawing, "class1")
            expect(menu.get_by_role("menuitem", name="Add Uplink…", exact=True)).to_have_count(1)
            expect(menu.get_by_role("menuitem", name="Remove Uplink", exact=True)).to_have_count(0)
            page.keyboard.press("Escape")
            self.uplink_menu(page, drawing, "class1", 4242).get_by_role(
                "menuitem", name="Remove Uplink", exact=True).click()
            expect(page.locator("#confirm-modal-title")).to_have_text("Remove the Uplink from class1?")
            expect(page.locator("#confirm-modal-message")).to_contain_text("MTU returns to 1500")
            page.locator("#confirm-ok").click()

            expect(port).to_be_hidden()
            expect(page.locator("#cross-connects-status")).to_contain_text("Removed the Uplink from class1")
            self.assertNotIn("class1", registry.cross_connects.uplinks)

    def test_the_uplink_dialog_names_the_value_at_fault_and_keeps_a_refusal_in_its_alert(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"):
            self.item_menu(page, drawing, "class1").get_by_role("menuitem", name="Add Uplink…", exact=True).click()
            dialog = page.locator("#uplink-modal")
            expect(dialog).to_be_visible()
            alert = page.locator("#uplink-error")
            vni = page.get_by_role("spinbutton", name="VNI", exact=True)
            far_end = page.get_by_role("textbox", name="Far end address", exact=True)
            mtu = page.get_by_role("spinbutton", name="MTU (optional)", exact=True)

            # The dialog checks its own values first: a VNI left empty is named, and focus goes to it.
            far_end.fill("not-an-address")
            page.locator("#uplink-confirm").click()
            expect(alert).to_have_text("VNI must be a whole number from 1 to 16777215.")
            expect(vni).to_be_focused()
            expect(vni).to_have_attribute("aria-invalid", "true")
            expect(vni).to_have_attribute("aria-describedby", re.compile(r"\buplink-error\b"))
            # The alert region is the form's first child, so a screen reader reaches it before the fields.
            expect(page.locator("#uplink-form > *").first).to_have_attribute("id", "uplink-error")

            # A refusal the server gives shows in the same alert region, which takes focus, and the dialog stays open.
            vni.fill("4242")
            page.locator("#uplink-confirm").click()
            expect(alert).to_have_text("The far end 'not-an-address' is not an IPv4 or IPv6 address")
            expect(alert).to_be_focused()
            expect(dialog).to_be_visible()
            self.assertNotIn("class1", registry.cross_connects.uplinks)

            # An IPv6 far end's default is 1430, so a larger MTU is named with that ceiling.
            far_end.fill("2001:db8::2")
            mtu.fill("1500")
            page.locator("#uplink-confirm").click()
            expect(alert).to_have_text("MTU must be a whole number from 1280 to 1430 for this far end.")
            expect(mtu).to_be_focused()
            expect(mtu).to_have_attribute("aria-describedby", re.compile(r"\buplink-error\b"))

            mtu.fill("")
            far_end.fill("192.0.2.2")
            page.locator("#uplink-confirm").click()
            expect(dialog).to_be_hidden()
            expect(drawing.get_by_role(
                "button", name=re.compile(r"^Uplink VNI 4242 → 192\.0\.2\.2"))).to_be_visible()

    def test_the_uplink_dialog_body_scrolls_inside_the_dialog_and_nothing_shows_below_its_footer(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        # A short window: the body must scroll inside the dialog and stop at its footer. Resized before the
        # menu opens: a resize closes an open menu, so it must land first.
        page.set_viewport_size({"width": 375, "height": 650})
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        self.item_menu(page, drawing, "class1").get_by_role("menuitem", name="Add Uplink…", exact=True).click()
        expect(page.locator("#uplink-modal")).to_be_visible()

        top = page.evaluate(self.UPLINK_BODY_LAYOUT, "uplink-form")
        self.assertTrue(top["bodyScrolls"])
        self.assertLessEqual(top["dialogBottom"], top["viewport"] + 1)

        # Part-way down, the footer sits on the body's bottom edge, so content scrolls beneath it, not past it.
        page.evaluate("() => { document.getElementById('uplink-form').scrollTop = 200; }")
        middle = page.evaluate(self.UPLINK_BODY_LAYOUT, "uplink-form")
        self.assertLessEqual(abs(middle["footerBottom"] - middle["bodyBottom"]), 1)

        # At the end, everything in the body ends above the footer.
        page.evaluate("() => { const b = document.getElementById('uplink-form'); b.scrollTop = b.scrollHeight; }")
        end = page.evaluate(self.UPLINK_BODY_LAYOUT, "uplink-form")
        self.assertLessEqual(end["lowestContent"], end["footerTop"] + 1)
        self.assertLessEqual(abs(end["footerBottom"] - end["bodyBottom"]), 1)

    def test_the_hub_is_marked_from_the_cross_connects_menu_and_the_details_say_what_rstp_made_of_it(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        roles = [{"role": "no_hub", "via": None}]

        async def role(name: str) -> Any:
            return roles[-1]

        with patch("mniplab.crossconnect.stp.set_hub_priority"), \
                patch.object(registry.cross_connects, "_rstp_role", side_effect=role):
            self.start_and_join(page)
            drawing = self.open_drawing(page)
            details = self.details_panel(page)
            expect(details.locator(".cross-connects-warning-line")).to_have_text(
                'No hub is set. On the server all the others connect to, turn on "This server is the hub".')

            item = self.item_menu(page, drawing, "class1").get_by_role(
                "menuitemcheckbox", name="This server is the hub", exact=True)
            expect(item).to_have_attribute("aria-checked", "false")
            roles.append({"role": "hub", "via": None})
            with page.expect_request(
                lambda request: request.method == "PUT" and request.url.endswith("/admin/cross-connects/class1/hub")
            ) as request:
                item.click()
            self.assertEqual(json.loads(request.value.post_data or "{}"), {"hub": True})
            expect(details.locator(".cross-connects-facts-line")).to_have_text("RSTP: hub")
            expect(self.item_menu(page, drawing, "class1").get_by_role(
                "menuitemcheckbox", name="This server is the hub", exact=True)).to_have_attribute("aria-checked", "true")

    def test_an_equipment_uplink_asks_for_its_filter_flag_and_then_shows_the_far_end_config(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=self.base_url)
        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"):
            self.item_menu(page, drawing, "class1").get_by_role("menuitem", name="Add Uplink…", exact=True).click()
            dialog = page.locator("#uplink-modal")
            expect(dialog).to_be_visible()
            # A server Uplink never asks for the flag; the far-end items wait for an equipment Uplink.
            expect(page.locator("#uplink-filter-row")).to_be_hidden()
            page.get_by_role("radio", name="Real equipment, a router or switch", exact=True).check()
            flag = page.get_by_role("checkbox", name="Pass DHCP and Router Advertisements", exact=True)
            expect(flag).to_be_visible()
            expect(flag).not_to_be_checked()
            expect(page.locator("#uplink-pass-dhcp-ra-hint")).to_contain_text(
                "Leave off to keep the Labs' DHCP servers and Router Advertisements away from your real network."
            )
            page.get_by_role("textbox", name="Far end address", exact=True).fill("192.0.2.2")
            page.get_by_role("spinbutton", name="VNI", exact=True).fill("4242")
            flag.check()
            with page.expect_request(
                lambda request: request.method == "POST"
                and request.url.endswith("/admin/cross-connects/class1/uplinks")
            ) as request:
                page.locator("#uplink-confirm").click()
            self.assertEqual(request.value.post_data_json, {
                "kind": "equipment", "far_end": "192.0.2.2", "vni": 4242, "port": 4789,
                "mtu": None, "pass_dhcp_ra": True,
            })

            # The dialog stays open on the far-end view: Linux first, its config filled in.
            device = page.get_by_role("combobox", name="Device", exact=True)
            expect(device).to_have_value("linux")
            expect(device.locator("option")).to_have_text([
                "Linux with iproute2", "MikroTik RouterOS 7", "Generic static-peer VXLAN",
            ])
            config = page.get_by_role("region", name="Config for the far end", exact=True)
            expect(config).to_contain_text("ip link add mn-vx4242 type vxlan id 4242")
            expect(config).to_contain_text("local 192.0.2.2")
            expect(config).to_contain_text("dstport 4789")
            expect(config).to_contain_text("mtu 1450")

            device.select_option(label="MikroTik RouterOS 7")
            expect(config).to_contain_text("vni=4242 port=4789 mtu=1450 local-address=192.0.2.2")

            page.get_by_role("button", name="Copy", exact=True).click()
            expect(page.locator("#uplink-copy-status")).to_have_text("Copied")
            expect(page.locator("#uplink-copy-status")).to_have_attribute("aria-live", "polite")
            copied = page.evaluate("() => navigator.clipboard.readText()")
            shown = page.evaluate("() => document.getElementById('uplink-snippet-text').textContent")
            self.assertEqual(copied, shown)
            self.assertIn("vni=4242", copied)

            page.get_by_role("button", name="Done", exact=True).click()
            expect(dialog).to_be_hidden()
            expect(page.locator("#cross-connects-status")).to_contain_text(
                "Added a VXLAN Uplink to class1: equipment 192.0.2.2, VNI 4242"
            )
            # The flag was ticked before the Uplink was made, so the menu's checkbox says it passes.
            menu = self.uplink_menu(page, drawing, "class1", 4242)
            expect(menu.get_by_role("menuitemcheckbox", name="Pass DHCP and Router Advertisements", exact=True)).to_have_attribute(
                "aria-checked", "true"
            )

    def test_the_menu_passes_dhcp_and_ra_refusals_stay_in_the_alert_and_far_end_config_reopens(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"):
            # Before any Uplink the menu has no far-end items.
            menu = self.item_menu(page, drawing, "class1")
            expect(menu.get_by_role("menuitem", name="Uplink…", exact=True)).to_have_count(0)
            expect(menu.get_by_role("menuitemcheckbox", name="Pass DHCP and Router Advertisements", exact=True)).to_have_count(0)
            page.keyboard.press("Escape")

            self.add_equipment_uplink(page, drawing, pass_dhcp_ra=False)
            page.get_by_role("button", name="Done", exact=True).click()
            flag = self.uplink_menu(page, drawing, "class1", 4242).get_by_role(
                "menuitemcheckbox", name="Pass DHCP and Router Advertisements", exact=True)
            expect(flag).to_have_attribute("aria-checked", "false")
            page.keyboard.press("Escape")

            # A refusal from the server stays in the page's alert, and the flag keeps the state the server holds.
            refusal = "Could not set the DHCP and Router Advertisements filter on class1: the host refused it"
            route = "**/admin/cross-connects/class1/uplinks/4242/pass-dhcp-ra"
            page.route(route, lambda request: request.fulfill(
                status=400, content_type="application/json", body=json.dumps({"detail": refusal}),
            ))
            self.uplink_menu(page, drawing, "class1", 4242).get_by_role(
                "menuitemcheckbox", name="Pass DHCP and Router Advertisements", exact=True
            ).click()
            expect(page.locator("#cross-connects-error")).to_have_text(refusal)
            page.unroute(route)

            # Choosing it again passes the flag: one request with the new value, and the alert clears.
            flag = self.uplink_menu(page, drawing, "class1", 4242).get_by_role(
                "menuitemcheckbox", name="Pass DHCP and Router Advertisements", exact=True)
            with page.expect_request(
                lambda request: request.method == "PUT"
                and request.url.endswith("/admin/cross-connects/class1/uplinks/4242/pass-dhcp-ra")
            ) as request:
                flag.click()
            self.assertEqual(request.value.post_data_json, {"pass_dhcp_ra": True})
            expect(page.locator("#cross-connects-status")).to_contain_text(
                "DHCP and Router Advertisements passed across the Uplink on class1"
            )
            expect(page.locator("#cross-connects-error")).to_be_empty()

            # The menu shows the flag as it now stands, and Uplink… reopens the far-end view.
            menu = self.uplink_menu(page, drawing, "class1", 4242)
            expect(menu.get_by_role("menuitemcheckbox", name="Pass DHCP and Router Advertisements", exact=True)).to_have_attribute(
                "aria-checked", "true"
            )
            menu.get_by_role("menuitem", name="Uplink…", exact=True).click()
            expect(page.locator("#uplink-modal-title")).to_have_text("Configure the far end of class1")
            expect(page.get_by_role("region", name="Config for the far end", exact=True)).to_contain_text(
                "ip link add mn-vx"
            )

    def test_a_server_uplinks_uplink_item_is_enabled_and_shows_the_values_the_far_server_needs_read_only(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"):
            self.item_menu(page, drawing, "class1").get_by_role("menuitem", name="Add Uplink…", exact=True).click()
            page.get_by_role("textbox", name="Far end address", exact=True).fill("192.0.2.2")
            page.get_by_role("spinbutton", name="VNI", exact=True).fill("4242")
            page.locator("#uplink-confirm").click()
            expect(page.locator("#uplink-modal")).to_be_hidden()

            # A server Uplink's Uplink… item is enabled, not disabled with a reason, and opens the far-end values.
            uplink_item = self.uplink_menu(page, drawing, "class1", 4242).get_by_role("menuitem", name="Uplink…", exact=True)
            expect(uplink_item).to_have_attribute("aria-disabled", "false")
            uplink_item.click()
            expect(page.locator("#uplink-modal-title")).to_have_text("Far end of class1")
            expect(page.locator("#uplink-server-view")).to_be_visible()
            values = page.locator("#uplink-server-values")
            expect(values).to_contain_text("203.0.113.10")
            expect(values).to_contain_text("4242")
            expect(values).to_contain_text("4789")
            expect(values).to_contain_text("1450")
            # Read-only and no config: no device to pick, no snippet to copy, and no field to type into.
            expect(page.get_by_role("combobox", name="Device", exact=True)).to_have_count(0)
            expect(page.get_by_role("region", name="Config for the far end", exact=True)).to_have_count(0)
            expect(page.locator("#uplink-server-view input")).to_have_count(0)
            page.locator("#uplink-server-done").click()
            expect(page.locator("#uplink-modal")).to_be_hidden()

    def test_a_refused_clipboard_says_so_and_selects_the_config_instead(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"):
            self.add_equipment_uplink(page, drawing, pass_dhcp_ra=False)
            page.evaluate("() => { navigator.clipboard.writeText = () => Promise.reject(new Error('refused')); }")
            page.get_by_role("button", name="Copy", exact=True).click()
            status = page.locator("#uplink-copy-status")
            expect(status).to_contain_text("The clipboard refused the copy")
            expect(status).to_contain_text("selected")
            selected = page.evaluate("() => window.getSelection().toString()")
            shown = page.evaluate("() => document.getElementById('uplink-snippet-text').textContent")
            self.assertEqual(selected.strip(), shown.strip())

    def test_the_far_end_view_scrolls_above_its_footer_at_375_by_650(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        # Resized before the menu opens: a resize closes an open menu, so it must land first.
        page.set_viewport_size({"width": 375, "height": 650})
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"):
            self.add_equipment_uplink(page, drawing, pass_dhcp_ra=False)
            expect(page.locator("#uplink-modal")).to_be_visible()

            view = page.evaluate(self.UPLINK_BODY_LAYOUT, "uplink-configure")
            self.assertLessEqual(view["dialogBottom"], view["viewport"] + 1)
            self.assertLessEqual(abs(view["footerBottom"] - view["bodyBottom"]), 1)
            # The wrapped config and the rest of the view are taller than the room beside the footer: the body scrolls.
            self.assertTrue(page.evaluate(
                "() => { const b = document.getElementById('uplink-configure'); return b.scrollHeight > b.clientHeight; }"
            ))
            # Scrolled to its end, everything ends above the pinned footer, which stays on the body's bottom edge.
            page.evaluate("() => { const b = document.getElementById('uplink-configure'); b.scrollTop = b.scrollHeight; }")
            end = page.evaluate(self.UPLINK_BODY_LAYOUT, "uplink-configure")
            self.assertLessEqual(end["lowestContent"], end["footerTop"] + 1)
            self.assertLessEqual(abs(end["footerBottom"] - end["bodyBottom"]), 1)
            # The snippet's long lines wrap inside its own block, never sideways across the view.
            self.assertFalse(page.evaluate(
                "() => { const b = document.getElementById('uplink-configure'); return b.scrollWidth > b.clientWidth + 1; }"
            ))

    def test_add_uplink_is_disabled_with_its_reason_until_this_server_has_an_uplink_address(self) -> None:
        settings.uplink_address = None
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        menu = self.item_menu(page, drawing, "class1")
        add = menu.get_by_role("menuitem", name=re.compile("^Add Uplink"))
        expect(add).to_have_attribute("aria-disabled", "true")
        expect(add).to_contain_text("Set this server's Uplink address in Server settings first")
        # Playwright refuses to click an aria-disabled item, so the keyboard user's activation is what is checked:
        # Enter on it opens no dialog and leaves the menu where it is.
        add.focus()
        page.keyboard.press("Enter")
        expect(menu).to_be_visible()
        expect(page.locator("#uplink-modal")).to_be_hidden()
        self.assertNotIn("class1", registry.cross_connects.uplinks)

    def test_the_uplink_dialog_shows_this_servers_uplink_address_read_only_at_its_top(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        self.item_menu(page, drawing, "class1").get_by_role("menuitem", name="Add Uplink…", exact=True).click()
        expect(page.locator("#uplink-modal")).to_be_visible()

        address = page.get_by_role("region", name="This server's Uplink address", exact=True)
        expect(address).to_contain_text("203.0.113.10")
        # Read-only: text, not a field, and above the fields it is for.
        expect(address.locator("input")).to_have_count(0)
        address_box = address.bounding_box()
        far_end_box = page.get_by_role("textbox", name="Far end address", exact=True).bounding_box()
        assert address_box is not None and far_end_box is not None
        self.assertLessEqual(address_box["y"] + address_box["height"], far_end_box["y"])
        # The editable fields are white like the dialog, not grey; the read-only panel is not.
        dialog_surface = page.evaluate(
            "() => getComputedStyle(document.querySelector('.modal-content.uplink-modal')).backgroundColor")
        for field_id in ("uplink-far-end", "uplink-vni", "uplink-port"):
            self.assertEqual(page.evaluate(
                f"() => getComputedStyle(document.getElementById('{field_id}')).backgroundColor"), dialog_surface)
        self.assertNotEqual(address.evaluate("el => getComputedStyle(el).backgroundColor"), dialog_surface)

    def test_the_far_end_values_are_in_view_at_1280_by_900_without_scrolling_the_dialog(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        # Resized before the menu opens: a resize closes an open menu, so it must land first.
        page.set_viewport_size({"width": 1280, "height": 900})
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        self.item_menu(page, drawing, "class1").get_by_role("menuitem", name="Add Uplink…", exact=True).click()
        expect(page.locator("#uplink-modal")).to_be_visible()

        view = page.evaluate("""() => {
            const values = document.getElementById('uplink-values').getBoundingClientRect();
            const body = document.getElementById('uplink-form');
            return {
                valuesBottom: values.bottom,
                bodyBottom: body.getBoundingClientRect().bottom,
                viewport: window.innerHeight,
                scrolled: body.scrollTop,
            };
        }""")
        self.assertLessEqual(view["valuesBottom"], min(view["bodyBottom"], view["viewport"]))
        self.assertEqual(view["scrolled"], 0)

    def test_the_snippet_wraps_instead_of_scrolling_sideways(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        # Resized before the menu opens: a resize closes an open menu, so it must land first.
        page.set_viewport_size({"width": 375, "height": 650})
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"):
            self.add_equipment_uplink(page, drawing, pass_dhcp_ra=False)
            snippet = page.locator("#uplink-snippet")
            expect(snippet).to_be_visible()
            self.assertEqual(snippet.evaluate("el => getComputedStyle(el).whiteSpace"), "pre-wrap")
            self.assertLessEqual(snippet.evaluate("el => el.scrollWidth - el.clientWidth"), 1)

    def test_an_uplink_address_saved_in_server_settings_reaches_the_page_and_the_uplink_dialog(self) -> None:
        previous = registry.settings_store
        registry.settings_store = SettingsStore(
            os.path.join(self.tmp.name, "settings.json"), settings,
            lambda: list(registry.cross_connects.uplinks),
        )
        self.addCleanup(setattr, registry, "settings_store", previous)
        self.addCleanup(setattr, settings, "uplink_address", settings.uplink_address)
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)

        page.locator("#account-menu-btn").click()
        page.get_by_role("menuitem", name="Server settings", exact=True).click()
        dialog = page.get_by_role("dialog", name="Server settings")
        expect(dialog).to_be_visible()
        dialog.get_by_role("tab", name="Network", exact=True).click()
        network = dialog.get_by_role("tabpanel", name="Network")
        field = network.get_by_label("Uplink address", exact=True)
        expect(field).to_have_value("203.0.113.10")
        field.fill("198.51.100.44")
        network.get_by_role("button", name="Save", exact=True).click()
        expect(network.get_by_role("status")).to_have_text(re.compile("^Saved"))
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()

        self.item_menu(page, drawing, "class1").get_by_role("menuitem", name="Add Uplink…", exact=True).click()
        expect(page.locator("#uplink-modal")).to_be_visible()
        expect(page.get_by_role("region", name="This server's Uplink address", exact=True)).to_contain_text(
            "198.51.100.44")


    def test_a_disabled_member_is_dotted_its_lab_box_is_marked_and_its_menu_offers_enable(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)

        drawing.get_by_role("button", name=re.compile("^learner2's r1-eth1")).click()
        page.get_by_role("menu").get_by_role("menuitem", name="Disable", exact=True).click()
        expect(page.get_by_role("status").filter(has_text="Disabled learner2 r1-eth1 on class1")).to_be_visible()
        expect(drawing.locator("line.cross-connects-member-line.disabled")).to_have_count(1, timeout=15000)
        expect(drawing.locator(".cross-connects-group.disabled .cross-connects-badge-disabled")).to_have_count(1)
        # The badge sits above the Lab's box, the Uplink badge's shape, and never over the Group's name.
        badge = drawing.locator(".cross-connects-group.disabled > .cross-connects-badge").bounding_box()
        name = drawing.locator(".cross-connects-group.disabled .cross-connects-name").bounding_box()
        assert badge is not None and name is not None
        self.assertFalse(
            badge["x"] < name["x"] + name["width"] and name["x"] < badge["x"] + badge["width"]
            and badge["y"] < name["y"] + name["height"] and name["y"] < badge["y"] + badge["height"],
            "the DISABLED badge covers the Group's name",
        )
        expect(page.locator("#cross-connects-details-body .cross-connects-table")).to_contain_text("DISABLED")

        # The Lab stays a member, so the Cross-connect still counts it and its menu offers Enable, not Disable.
        drawing.get_by_role("button", name=re.compile("^learner2's r1-eth1")).click()
        menu = page.get_by_role("menu")
        expect(menu.get_by_role("menuitem", name="Disable", exact=True)).to_have_count(0)
        expect(menu.get_by_role("menuitem", name="Disconnect", exact=True)).to_be_visible()
        menu.get_by_role("menuitem", name="Enable", exact=True).click()
        expect(page.get_by_role("status").filter(has_text="Enabled learner2 r1-eth1 on class1")).to_be_visible()
        expect(drawing.locator("line.cross-connects-member-line.disabled")).to_have_count(0, timeout=15000)
        expect(drawing.get_by_role("button", name=re.compile("^class1: 2 Labs"))).to_be_visible()

    def test_two_uplinks_are_drawn_and_listed_each_with_its_own_menu_and_detail(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"):
            for far_end, vni in (("192.0.2.2", 4242), ("192.0.2.3", 4243)):
                created = page.request.post(
                    self.base_url + "/api/admin/cross-connects/class1/uplinks",
                    data={"kind": "server", "far_end": far_end, "vni": vni, "port": 4789,
                          "mtu": None, "pass_dhcp_ra": False},
                )
                self.assertTrue(created.ok)
            first = drawing.get_by_role("button", name=re.compile(r"^Uplink VNI 4242 → 192\.0\.2\.2"))
            second = drawing.get_by_role("button", name=re.compile(r"^Uplink VNI 4243 → 192\.0\.2\.3"))
            expect(first).to_be_visible(timeout=15000)
            expect(second).to_be_visible()
            first_box, second_box = first.bounding_box(), second.bounding_box()
            assert first_box is not None and second_box is not None
            self.assertLess(first_box["y"], second_box["y"])
            expect(page.locator("#cross-connects-list .cross-connects-option-uplink")).to_have_count(2)
            rows = page.locator("#cross-connects-details-body .cross-connects-uplinks-table tbody tr")
            expect(rows).to_have_count(2)
            expect(rows.nth(0)).to_contain_text("4242")
            expect(rows.nth(1)).to_contain_text("4243")
            # The duplicates note is said once, not once per Uplink.
            expect(page.locator("#cross-connects-details-body").get_by_text(
                "Labs beyond an Uplink are not checked for duplicates.")).to_have_count(1)

            xc_menu = self.item_menu(page, drawing, "class1")
            expect(xc_menu.get_by_role("menuitem", name="Add Uplink…", exact=True)).to_have_count(1)
            expect(xc_menu.get_by_role("menuitem", name="Disable Uplink", exact=True)).to_have_count(0)
            page.keyboard.press("Escape")

            # Disabling one Uplink touches only it; removing it asks, saying the other Uplink keeps carrying.
            self.uplink_menu(page, drawing, "class1", 4243).get_by_role(
                "menuitem", name="Disable Uplink", exact=True).click()
            expect(page.get_by_role("status").filter(has_text="Disabled the Uplink on class1 (VNI 4243)")).to_be_visible()
            expect(drawing.locator(".cross-connects-badge-disabled")).to_have_count(1, timeout=15000)
            self.uplink_menu(page, drawing, "class1", 4242).get_by_role(
                "menuitem", name="Remove Uplink", exact=True).click()
            expect(page.locator("#confirm-modal-message")).to_have_text(
                "This cuts 192.0.2.2 off class1. The other Uplinks keep carrying it."
            )
            page.locator("#confirm-ok").click()
            expect(first).to_be_hidden(timeout=15000)
            expect(second).to_be_visible()
            self.assertEqual(sorted(registry.cross_connects.uplinks[CrossConnectName("class1")]), [4243])
            page.request.delete(self.base_url + "/api/admin/cross-connects/class1/uplinks/4243")

    def test_a_ring_found_reads_in_the_list_the_details_and_the_pill_and_is_announced_and_enable_clears_it(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        # The probes this server has seen come back, faked as the flow count: once the ring closes,
        # each probe sent out through the Uplink 4243 comes back, until that Uplink is Disabled.
        ring = {"closed": False, "count": 0}

        def send_ring_probe(_name: str, device: str, _mac: bytes) -> None:
            if ring["closed"] and device == "xu-4243":
                ring["count"] += 1

        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"), \
                patch.object(registry.cross_connects.host, "send_ring_probe", send_ring_probe), \
                patch("mniplab.crossconnect.flows.ring_return_count", side_effect=lambda _name, skip=(): ring["count"]):
            for far_end, vni in (("192.0.2.2", 4242), ("192.0.2.3", 4243)):
                created = page.request.post(
                    self.base_url + "/api/admin/cross-connects/class1/uplinks",
                    data={"kind": "server", "far_end": far_end, "vni": vni, "port": 4789,
                          "mtu": None, "pass_dhcp_ra": False},
                )
                self.assertTrue(created.ok)
            expect(drawing.locator(".cross-connects-uplink")).to_have_count(2, timeout=15000)

            ring["closed"] = True
            expect(page.get_by_role("status").filter(
                has_text="Ring found on class1: Uplink VNI 4243 was Disabled")).to_be_visible(timeout=15000)
            expect(drawing.locator(".cross-connects-badge-disabled .cross-connects-badge-text")).to_have_text(
                "DISABLED · ring found")
            expect(drawing.get_by_role("button", name="Uplink VNI 4243 → 192.0.2.3: disabled, ring found",
                                       exact=True)).to_be_visible()
            expect(page.locator("#cross-connects-list .cross-connects-option-uplink").nth(1)).to_contain_text(
                "DISABLED · ring found")
            rows = page.locator("#cross-connects-details-body .cross-connects-uplinks-table tbody tr")
            expect(rows.nth(1)).to_contain_text("disabled, ring found. Two paths join the same servers. "
                                                     "Remove the extra Uplink, then enable this one.")
            expect(rows.nth(0)).not_to_contain_text("ring found")

            self.uplink_menu(page, drawing, "class1", 4243).get_by_role(
                "menuitem", name="Enable Uplink", exact=True).click()
            expect(drawing.locator(".cross-connects-badge-disabled")).to_have_count(0, timeout=15000)
            expect(page.locator("#cross-connects-details-body")).not_to_contain_text("ring found")
            for vni in (4242, 4243):
                page.request.delete(self.base_url + f"/api/admin/cross-connects/class1/uplinks/{vni}")

    def test_a_spare_reads_in_the_list_the_details_and_the_pill_is_announced_and_has_no_enable(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        blocked: Set[str] = set()  # the Uplink devices RSTP is faked to block
        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"), \
                patch("mniplab.crossconnect.flows.ring_return_count", side_effect=lambda _name, skip=(): 0), \
                patch("mniplab.crossconnect.stp.uplink_blocked", side_effect=lambda device: device in blocked):
            for far_end, vni in (("192.0.2.2", 4242), ("192.0.2.3", 4243)):
                created = page.request.post(
                    self.base_url + "/api/admin/cross-connects/class1/uplinks",
                    data={"kind": "server", "far_end": far_end, "vni": vni, "port": 4789,
                          "mtu": None, "pass_dhcp_ra": False},
                )
                self.assertTrue(created.ok)
            expect(drawing.locator(".cross-connects-uplink")).to_have_count(2, timeout=15000)

            blocked.add("xu-4243")
            expect(page.get_by_role("status").filter(
                has_text="Uplink VNI 4243 on class1 is a spare, blocked by RSTP")).to_be_visible(timeout=15000)
            expect(drawing.get_by_role("button", name=re.compile(
                r"^Uplink VNI 4243 → 192\.0\.2\.3: SPARE · blocked by RSTP"))).to_be_visible()
            expect(drawing.locator(".cross-connects-uplink-spare .cross-connects-uplink-state")).to_have_text(
                re.compile(r"SPARE · blocked by RSTP"))
            # No keepalive has come from the spare's far end, so its pill keeps saying DOWN, as the list line does.
            expect(drawing.locator(".cross-connects-uplink-spare .cross-connects-uplink-state")).to_have_text(
                "SPARE · blocked by RSTP · DOWN")
            # Only the spare is under test: the other Uplink hears nothing, so it alone reads DOWN.
            expect(drawing.locator(".cross-connects-uplink-spare")).to_have_count(1)
            expect(drawing.locator(".cross-connects-uplink-spare .cross-connects-badge")).to_have_count(0)
            expect(drawing.locator(".cross-connects-badge-disabled")).to_have_count(0)
            expect(page.locator("#cross-connects-list .cross-connects-option-uplink").nth(1)).to_have_text(
                "→ 192.0.2.3 · SPARE · DOWN")
            expect(page.locator("#cross-connects-list .cross-connects-option-uplink").nth(0)).not_to_contain_text(
                "SPARE")
            expect(page.locator("#cross-connects-details-body .cross-connects-uplinks-table tbody tr").nth(1)
                   ).to_contain_text("SPARE · blocked by RSTP")
            # A spare's menu is as for any enabled Uplink: Disable, never Enable.
            menu = self.uplink_menu(page, drawing, "class1", 4243)
            expect(menu.get_by_role("menuitem", name="Enable Uplink", exact=True)).to_have_count(0)
            expect(menu.get_by_role("menuitem", name="Disable Uplink", exact=True)).to_have_count(1)
            page.keyboard.press("Escape")

            blocked.clear()
            expect(page.get_by_role("status").filter(
                has_text="Uplink VNI 4243 on class1 is carrying the class again")).to_be_visible(timeout=15000)
            expect(page.locator("#cross-connects-details-body")).not_to_contain_text("SPARE", timeout=15000)
            for vni in (4242, 4243):
                page.request.delete(self.base_url + f"/api/admin/cross-connects/class1/uplinks/{vni}")

    def test_the_details_show_the_members_mtu_and_removing_the_smallest_uplink_says_it_rises(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"):
            for far_end, vni in (("192.0.2.2", 4242), ("2001:db8::2", 4243)):
                created = page.request.post(
                    self.base_url + "/api/admin/cross-connects/class1/uplinks",
                    data={"kind": "server", "far_end": far_end, "vni": vni, "port": 4789,
                          "mtu": None, "pass_dhcp_ra": False},
                )
                self.assertTrue(created.ok)
            body = page.locator("#cross-connects-details-body")
            expect(body.locator(".cross-connects-facts-line")).to_contain_text("MTU 1430", timeout=15000)

            self.uplink_menu(page, drawing, "class1", 4243).get_by_role(
                "menuitem", name="Remove Uplink", exact=True).click()
            expect(page.locator("#confirm-modal-message")).to_have_text(
                "This cuts 2001:db8::2 off class1. The other Uplinks keep carrying it. Members' MTU becomes 1450."
            )
            page.locator("#confirm-ok").click()
            expect(body.locator(".cross-connects-facts-line")).to_contain_text("MTU 1450", timeout=15000)
            page.request.delete(self.base_url + "/api/admin/cross-connects/class1/uplinks/4242")

    def test_a_server_uplink_reads_down_with_an_amber_badge_and_can_be_disabled_and_enabled(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        # The test server runs no tunnel: the keepalive is not started, so nothing from the far end is heard.
        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"):
            created = page.request.post(
                self.base_url + "/api/admin/cross-connects/class1/uplinks",
                data={"kind": "server", "far_end": "192.0.2.2", "vni": 4242, "port": 4789,
                      "mtu": None, "pass_dhcp_ra": False},
            )
            self.assertTrue(created.ok)
            expect(drawing.locator(".cross-connects-uplink-down")).to_have_count(1, timeout=15000)
            expect(drawing.locator(".cross-connects-badge-down")).to_have_count(1)
            expect(page.locator("#cross-connects-list")).to_contain_text("DOWN")

            menu = self.uplink_menu(page, drawing, "class1", 4242)
            menu.get_by_role("menuitem", name="Disable Uplink", exact=True).click()
            expect(page.get_by_role("status").filter(has_text="Disabled the Uplink on class1 (VNI 4242)")).to_be_visible()
            expect(drawing.locator(".cross-connects-badge-disabled")).to_have_count(1, timeout=15000)
            expect(drawing.locator(".cross-connects-badge-down")).to_have_count(0)
            expect(page.locator("#cross-connects-details-body .cross-connects-uplinks-table")).to_contain_text("disabled")

            menu = self.uplink_menu(page, drawing, "class1", 4242)
            menu.get_by_role("menuitem", name="Enable Uplink", exact=True).click()
            expect(page.get_by_role("status").filter(has_text="Enabled the Uplink on class1 (VNI 4242)")).to_be_visible()
            expect(drawing.locator(".cross-connects-badge-disabled")).to_have_count(0, timeout=15000)
            expect(drawing.locator(".cross-connects-badge-down")).to_have_count(1)
            page.request.delete(self.base_url + "/api/admin/cross-connects/class1/uplinks/4242")

    def test_a_server_uplink_that_hears_its_far_end_reads_far_end_up_in_green(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        # The far end's keepalives are faked as a keepalive flow count that grows on every read, as a live
        # tunnel's does between samples; the frame count grows with it.
        frames = iter(range(1, 1_000_000))
        keepalives = iter(range(1, 1_000_000))
        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"), \
                patch("mniplab.crossconnect.uplink.rx_packets", side_effect=lambda _device: next(frames)), \
                patch("mniplab.crossconnect.flows.keepalive_count", side_effect=lambda _name, _vni: next(keepalives)):
            created = page.request.post(
                self.base_url + "/api/admin/cross-connects/class1/uplinks",
                data={"kind": "server", "far_end": "192.0.2.2", "vni": 4242, "port": 4789,
                      "mtu": None, "pass_dhcp_ra": False},
            )
            self.assertTrue(created.ok)

            entry = page.locator("#cross-connects-list [role='option']").filter(has_text="class1")
            expect(entry.locator(".cross-connects-option-uplink")).to_have_text("→ 192.0.2.2 · ● up", timeout=15000)
            expect(entry.locator(".cross-connects-dot")).to_have_count(1)
            # Green: the dot is #15803d and the words #166534, both on the page's light surface.
            expect(entry.locator(".cross-connects-dot")).to_have_css("color", "rgb(21, 128, 61)")
            expect(drawing.locator(".cross-connects-uplink-up")).to_have_count(1)
            expect(drawing.locator(".cross-connects-uplink-state")).to_contain_text("far end up")
            expect(drawing.locator(".cross-connects-uplink-state")).to_have_css("fill", "rgb(22, 101, 52)")
            expect(drawing.locator(".cross-connects-uplink-state .cross-connects-dot")).to_have_count(1)
            expect(drawing.locator(".cross-connects-badge-down")).to_have_count(0)
            page.request.delete(self.base_url + "/api/admin/cross-connects/class1/uplinks/4242")

    def test_an_equipment_uplink_reads_no_frames_yet_and_is_never_drawn_down(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        drawing = self.open_drawing(page)
        self.add_equipment_uplink(page, drawing, pass_dhcp_ra=False)
        page.get_by_role("button", name="Done", exact=True).click()

        expect(drawing.locator(".cross-connects-uplink-state")).to_have_text("no frames yet", timeout=15000)
        expect(page.locator("#cross-connects-list")).to_contain_text("no frames yet")
        expect(drawing.locator(".cross-connects-badge-down")).to_have_count(0)
        self.assertNotIn("DOWN", self.drawn_texts(drawing))

    def test_equipment_silent_for_two_minutes_reads_quiet_in_amber_everywhere_and_never_down(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)

        def silent(route: Any) -> None:
            # The equipment was heard once, 150 s ago: the listing's own fields, as the sampler would give them.
            response = route.fetch()
            body = response.json()
            for cross_connect in body["cross_connects"]:
                for uplink in cross_connect["uplinks"]:
                    uplink.update(far_end_state="up", last_heard_seconds=150)
            route.fulfill(response=response, json=body)

        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"):
            created = page.request.post(
                self.base_url + "/api/admin/cross-connects/class1/uplinks",
                data={"kind": "equipment", "far_end": "192.0.2.2", "vni": 4242, "port": 4789,
                      "mtu": None, "pass_dhcp_ra": False},
            )
            self.assertTrue(created.ok)
            page.route("**/api/admin/cross-connects", silent)
            drawing = self.open_drawing(page)

            word = page.locator("#cross-connects-list .cross-connects-word-quiet")
            expect(word).to_have_text("quiet 2 min")
            expect(word).to_have_css("color", "rgb(146, 64, 14)")
            state = drawing.locator(".cross-connects-uplink-quiet .cross-connects-uplink-state")
            expect(state).to_have_text("quiet, no frames for 2 min")
            expect(drawing.get_by_role(
                "button", name="Uplink VNI 4242 → 192.0.2.2: quiet, no frames for 2 min", exact=True)).to_be_visible()
            expect(page.locator(".cross-connects-uplinks-table tbody tr")).to_contain_text("quiet, no frames for 2 min")
            expect(drawing.locator(".cross-connects-badge-down")).to_have_count(0)
            self.assertNotIn("DOWN", self.drawn_texts(drawing))
            page.unroute("**/api/admin/cross-connects")
            page.request.delete(self.base_url + "/api/admin/cross-connects/class1/uplinks/4242")

    def test_a_far_end_duplicate_carries_the_badge_a_summary_line_and_the_uplink_limit_notes(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.join_lab_alone(page, "learner1", "ospf-lab", "class1")
        drawing = self.open_drawing(page)
        # The far end is faked as using learner1's address, 10.77.0.1, over its Uplink; the server runs in this process.
        # Its answers arrive after the Uplink is made, so they count from the Uplink's zero point.
        counts = {"10.77.0.1": 0}
        with patch.object(registry.cross_connects, "_start_keepalive"), \
                patch.object(registry.cross_connects, "_stop_keepalive"), \
                patch("mniplab.crossconnect.flows.address_counts", return_value=counts):
            created = page.request.post(
                self.base_url + "/api/admin/cross-connects/class1/uplinks",
                data={"kind": "server", "far_end": "192.0.2.2", "vni": 4242, "port": 4789,
                      "mtu": None, "pass_dhcp_ra": False},
            )
            self.assertTrue(created.ok)
            counts["10.77.0.1"] = 2
            expect(drawing.locator("svg text", has_text="DUPLICATE")).to_have_count(1, timeout=15000)
            expect(page.locator("#cross-connects-list")).to_contain_text("DUPLICATE", timeout=15000)
            details = page.locator("#cross-connects-details-body")
            expect(details).to_contain_text("the far end of Uplink VNI 4242 (192.0.2.2) uses 10.77.0.1, which learner1 also has")
            expect(details).to_contain_text("Labs beyond an Uplink are not checked for duplicates.")

            self.item_menu(page, drawing, "class1").get_by_role("menuitem", name="Edit members…", exact=True).click()
            expect(page.locator("#membership-modal")).to_be_visible()
            expect(page.locator("#membership-uplink-note")).to_be_visible()
            expect(page.locator("#membership-uplink-note")).to_contain_text("not checked for duplicates when they connect")
            page.locator("#membership-cancel").click()
            page.request.delete(self.base_url + "/api/admin/cross-connects/class1/uplinks/4242")

    def test_the_page_draws_the_duplicates_the_listing_names_and_adds_none_of_its_own(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        listing: dict[str, list[dict[str, Any]]] = {"duplicates": []}

        def with_listed_duplicates(route: Any) -> None:
            # The listing's duplicates replaced by the test's. The Labs still share an address, so a page that
            # worked its own duplicates out would badge the Cross-connect even when the listing names none.
            response = route.fetch()
            body = response.json()
            for cross_connect in body["cross_connects"]:
                if cross_connect["name"] == "class1":
                    cross_connect["duplicates"] = list(listing["duplicates"])
            route.fulfill(response=response, json=body)

        page.route("**/api/admin/cross-connects", with_listed_duplicates)
        drawing = self.open_drawing(page)

        expect(page.locator("#cross-connects-list")).not_to_contain_text("DUPLICATE")
        self.assertNotIn("DUPLICATE", self.drawn_texts(drawing))

        # A far end seen using the address of a Lab with no Group is named on the listing by the Lab, never as null.
        listing["duplicates"] = [{
            "kind": "address", "value": "10.77.0.9", "members": ["OSPF Ring"],
            "source": "far_end", "far_end": "192.0.2.2", "vni": 4242,
        }]
        page.reload()
        self.open_drawing(page)

        details = page.locator("#cross-connects-details-body")
        expect(details).to_contain_text("the far end of Uplink VNI 4242 (192.0.2.2) uses 10.77.0.9, which OSPF Ring also has")
        expect(details).not_to_contain_text("null")
    def test_two_labs_sharing_an_autonomous_system_are_named_by_their_groups_in_the_details(self) -> None:
        self.external.plan["transit-isp-lab"] = ("10.77.0.4/24", 65003)  # the AS bgp-lab runs BGP in
        page = self.signed_in_as("instructor1", "instructor")
        members = [
            {"key": self.start_lab(page, group, example), "node": "r1", "interface": "r1-eth1"}
            for group, example in (("learner3", "bgp-lab"), ("learner4", "transit-isp-lab"))
        ]
        flags = page.request.post(
            self.base_url + "/api/admin/cross-connects/preview",
            data={"name": "class2", "members": members, "create": True},
        ).json()["duplicates"]
        created = page.request.post(
            self.base_url + "/api/admin/cross-connects",
            data={"name": "class2", "members": members, "confirm": True, "seen_duplicates": flags},
        )
        self.assertTrue(created.ok)

        page.get_by_role("tab", name="Cross-connects", exact=True).click()
        drawing = page.get_by_role("region", name="Cross-connects drawing", exact=True)
        expect(drawing.get_by_role("button", name=re.compile("^class2:"))).to_be_visible()
        page.get_by_role("option", name=re.compile("^class2")).click()

        details = self.details_panel(page)
        expect(details).to_contain_text("learner3 and learner4 share AS 65003")
        expect(details.locator("tr.cross-connects-duplicate-row")).to_have_count(2)

    def test_a_fallback_choice_is_fitted_like_any_other_choice(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        self.join_lab_alone(page, "learner3", "bgp-lab", "class2")
        self.open_drawing(page)
        page.get_by_role("option", name=re.compile("^class2")).click()
        expect(page.get_by_role("option", name=re.compile("^class2"))).to_have_attribute("aria-selected", "true")
        # Zoomed in past the fit, a drawing left at the zoom it had would spill out of the canvas.
        for _ in range(3):
            page.locator("#cross-connects-zoom-in").click()

        page.request.delete(self.base_url + "/api/admin/cross-connects/class2")

        expect(page.get_by_role("option", name=re.compile("^class1"))).to_have_attribute(
            "aria-selected", "true", timeout=20000)
        fitted = page.evaluate("""() => {
            const canvas = document.getElementById('cross-connects-canvas').getBoundingClientRect();
            const drawn = document.querySelector('#cross-connects-canvas .cross-connects-root').getBoundingClientRect();
            return drawn.left >= canvas.left && drawn.right <= canvas.right
                && drawn.top >= canvas.top && drawn.bottom <= canvas.bottom;
        }""")
        self.assertTrue(fitted)


    def add_external_on_r2(self, key: str) -> None:
        """Give a running fake Lab a second External Interface, r2-eth1, which no Cross-connect holds."""
        child = next(c for c in self.external.children if c.key == key)
        lab = child.handle.net
        r2 = next(host for host in lab.hosts if host.name == "r2")
        end = FakeIntf("r2-eth1", r2, ip="10.77.1.1", prefix_len="24")
        r2.addIntf(end)
        lab.external_interfaces.append(ExternalInterface(node=r2, intf=end, host_end=HostEnd(f"{key}-xi1")))
        self.kernel.add_host_end(f"{key}-xi1")

    def listed_members(self, page: Page) -> dict[str, list[dict[str, Any]]]:
        """Each Cross-connect's members as the listing gives them, by Cross-connect name."""
        listing = page.request.get(self.base_url + "/api/admin/cross-connects").json()
        return {entry["name"]: entry["members"] for entry in listing["cross_connects"]}

    def group_menu_item(self, page: Page, group: str, cross_connect: str, name: str) -> Locator:
        """A menu item of a Lab's box on a Cross-connect, from the menu the box opens."""
        return page.get_by_role(
            "menu", name=f"Actions for {group} connected to {cross_connect}", exact=True
        ).get_by_role("menuitem", name=name, exact=True)

    def member_line_menu(self, page: Page, drawing: Locator, group: str, interface: str) -> Locator:
        """Open a member line's menu from the keyboard; it is open when this returns.

        The member lines of one Lab to one Cross-connect lie on each other, so the
        upper line takes every pointer press meant for the lower one. Focus and Enter
        reach each line as a keyboard user does.
        """
        drawing.get_by_role("button", name=re.compile(f"^{re.escape(group)}'s {re.escape(interface)}")).focus()
        page.keyboard.press("Enter")
        menu = page.get_by_role("menu", name=re.compile(f"^Actions for {re.escape(group)}'s {re.escape(interface)} on "))
        expect(menu).to_be_visible()
        return menu

    def test_a_lab_with_one_interface_on_a_cross_connect_and_one_free_is_not_connected_and_its_menu_never_disconnects(
        self,
    ) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        key = self.start_lab(page, "learner1", "ospf-lab")
        self.add_external_on_r2(key)
        self.join(page, [{"key": key, "node": "r1", "interface": "r1-eth1"}])
        self.open_drawing(page)

        expect(page.get_by_role("heading", name="Not connected", exact=True)).to_be_visible()
        expect(self.not_connected_button(page, "learner1", "New Cross-connect…")).to_be_visible()
        connect = self.not_connected_button(page, "learner1", "Connect to…")
        connect.click()
        menu = page.get_by_role("menu", name="Actions for learner1", exact=True)
        expect(menu).to_be_visible()
        expect(menu.get_by_role("menuitem", name="Add to class1…", exact=True)).to_be_visible()
        expect(menu.get_by_role("menuitem", name="Disconnect", exact=True)).to_have_count(0)
        page.keyboard.press("Escape")
        expect(connect).to_be_focused()

    def test_a_group_box_disables_and_enables_only_its_interface_on_the_cross_connect_drawn(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        key = self.start_lab(page, "learner1", "ospf-lab")
        self.add_external_on_r2(key)
        self.join(page, [{"key": key, "node": "r1", "interface": "r1-eth1"}])
        self.join(page, [{"key": key, "node": "r2", "interface": "r2-eth1"}], name="class2")
        drawing = self.open_drawing(page)
        group_box = drawing.get_by_role("button", name=re.compile("^learner1: "))

        group_box.click()
        self.group_menu_item(page, "learner1", "class1", "Disable").click()
        expect(page.get_by_role("status").filter(has_text="Disabled learner1 r1-eth1 on class1")).to_be_visible()
        listed = self.listed_members(page)
        self.assertEqual([m["disabled"] for m in listed["class1"]], [True])
        self.assertEqual([m["disabled"] for m in listed["class2"]], [False])

        # The status speaks before the drawing is reread, and an open menu keeps the items it opened with.
        expect(group_box).to_have_accessible_name(re.compile("disabled$"))
        group_box.click()
        self.group_menu_item(page, "learner1", "class1", "Enable").click()
        expect(page.get_by_role("status").filter(has_text="Enabled learner1 r1-eth1 on class1")).to_be_visible()
        self.assertEqual([m["disabled"] for m in self.listed_members(page)["class1"]], [False])

    def test_a_slow_poll_does_not_undo_what_an_action_drew(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        key = self.start_lab(page, "learner1", "ospf-lab")
        self.join(page, [{"key": key, "node": "r1", "interface": "r1-eth1"}])
        drawing = self.open_drawing(page)
        group_box = drawing.get_by_role("button", name=re.compile("^learner1: "))
        poll = HeldReply(page, "**/api/admin/cross-connects")
        page.evaluate("""() => {
            import('/static/js/lab/cross-connects-page.js').then(m => m.refreshCrossConnectsPageNow());
        }""")
        poll.wait()

        group_box.click()
        self.group_menu_item(page, "learner1", "class1", "Disable").click()
        expect(group_box).to_have_accessible_name(re.compile("disabled$"))
        poll.release()

        expect(group_box).to_have_accessible_name(re.compile("disabled$"), timeout=1000)

    def test_a_group_box_disconnects_only_its_interface_on_the_cross_connect_drawn_by_the_disconnect_route(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        key = self.start_lab(page, "learner1", "ospf-lab")
        self.add_external_on_r2(key)
        self.join(page, [{"key": key, "node": "r1", "interface": "r1-eth1"}])
        self.join(page, [{"key": key, "node": "r2", "interface": "r2-eth1"}], name="class2")
        drawing = self.open_drawing(page)
        requests: list[tuple[str, str]] = []
        page.on("request", lambda request: requests.append((request.method, request.url)))

        drawing.get_by_role("button", name=re.compile("^learner1: ")).click()
        self.group_menu_item(page, "learner1", "class1", "Disconnect").click()

        expect(page.get_by_role("status").filter(has_text="Disconnected learner1 r1-eth1 from class1")).to_be_visible()
        expect(drawing.get_by_role("button", name=re.compile("^class1:"))).to_have_count(0, timeout=15000)
        self.assertEqual(
            {name: [m["interface"] for m in members] for name, members in self.listed_members(page).items()},
            {"class2": ["r2-eth1"]},
        )
        self.assertIn(("POST", self.base_url + "/api/admin/cross-connects/class1/disconnect"), requests)
        self.assertFalse(any(url.endswith("/leave") for _, url in requests))

    def test_a_refusal_for_one_interface_stays_shown_when_the_next_succeeds(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        key = self.start_lab(page, "learner1", "ospf-lab")
        self.add_external_on_r2(key)
        self.join(page, [{"key": key, "node": node, "interface": f"{node}-eth1"} for node in ("r1", "r2")])
        drawing = self.open_drawing(page)

        def refuse_r1(route: Route) -> None:
            if (route.request.post_data_json or {}).get("node") == "r1":
                route.fulfill(status=400, json={"detail": "r1 refused."})
            else:
                route.fallback()

        page.route("**/api/admin/cross-connects/members/disable", refuse_r1)
        page.route("**/api/admin/cross-connects/class1/disconnect", refuse_r1)
        error = page.locator("#cross-connects-error")
        for action, done in (("Disable", "Disabled learner1 r2-eth1"), ("Disconnect", "Disconnected learner1 r2-eth1")):
            with self.subTest(action=action):
                drawing.get_by_role("button", name=re.compile("^learner1: ")).click()
                self.group_menu_item(page, "learner1", "class1", action).click()
                expect(page.get_by_role("status").filter(has_text=done)).to_be_visible()
                expect(error).to_have_text("r1 refused.")

    def test_emptying_a_hub_names_the_hub_mark_in_remove_the_members_dialog_and_a_group_box_disconnect(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        key = self.start_lab(page, "learner1", "ospf-lab")
        self.join(page, [{"key": key, "node": "r1", "interface": "r1-eth1"}])
        drawing = self.open_drawing(page)
        with patch("mniplab.crossconnect.stp.set_hub_priority"):
            marked = page.request.put(self.base_url + "/api/admin/cross-connects/class1/hub", data={"hub": True})
            self.assertTrue(marked.ok, marked.text())
            page.reload()
            page.get_by_role("tab", name="Cross-connects", exact=True).click()

            self.item_menu(page, drawing, "class1").get_by_role("menuitem", name="Remove…", exact=True).click()
            expect(page.locator("#confirm-modal-message")).to_contain_text("Its hub setting is removed too.")
            page.locator("#confirm-cancel").click()

            self.item_menu(page, drawing, "class1").get_by_role(
                "menuitem", name="Edit members…", exact=True).click()
            dialog = page.get_by_role("dialog", name="Members of class1", exact=True)
            dialog.get_by_role("checkbox", name=re.compile("^learner1 ")).uncheck()
            expect(dialog.locator("#membership-review")).to_contain_text(
                "removes the Cross-connect. Its hub setting is removed too.")
            dialog.get_by_role("button", name="Cancel", exact=True).click()

            drawing.get_by_role("button", name=re.compile("^learner1: ")).click()
            self.group_menu_item(page, "learner1", "class1", "Disconnect").click()
            confirm = page.get_by_role("dialog", name="Disconnect the last Lab from class1?", exact=True)
            expect(confirm).to_contain_text("Its hub setting is removed too.")
            confirm.get_by_role("button", name="Disconnect", exact=True).click()
            expect(drawing.get_by_role("button", name=re.compile("^class1:"))).to_have_count(0, timeout=15000)

    def test_a_cut_member_line_carries_its_own_disabled_badge_until_every_line_is_cut_and_its_lab_box_carries_one(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        key = self.start_lab(page, "learner1", "ospf-lab")
        self.add_external_on_r2(key)
        self.join(page, [
            {"key": key, "node": "r1", "interface": "r1-eth1"},
            {"key": key, "node": "r2", "interface": "r2-eth1"},
        ])
        drawing = self.open_drawing(page)
        line_badges = drawing.locator(".cross-connects-member-lines > .cross-connects-badge-disabled")
        box_badges = drawing.locator(".cross-connects-group > .cross-connects-badge-disabled")
        expect(line_badges).to_have_count(0)

        self.member_line_menu(page, drawing, "learner1", "r1-eth1").get_by_role(
            "menuitem", name="Disable", exact=True).click()
        expect(page.get_by_role("status").filter(has_text="Disabled learner1 r1-eth1 on class1")).to_be_visible()
        expect(line_badges).to_have_count(1, timeout=15000)
        expect(line_badges.locator("text.cross-connects-badge-text")).to_have_text("DISABLED")
        expect(box_badges).to_have_count(0)

        self.member_line_menu(page, drawing, "learner1", "r2-eth1").get_by_role(
            "menuitem", name="Disable", exact=True).click()
        expect(page.get_by_role("status").filter(has_text="Disabled learner1 r2-eth1 on class1")).to_be_visible()
        expect(box_badges).to_have_count(1, timeout=15000)
        expect(line_badges).to_have_count(0)

    def test_each_drawn_menu_is_named_after_the_member_line_or_the_uplink_or_the_cross_connect_it_acts_on(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        # The test server runs no tunnel: the keepalive is neither started nor stopped.
        for method in ("_start_keepalive", "_stop_keepalive"):
            keepalive = patch.object(registry.cross_connects, method)
            keepalive.start()
            self.addCleanup(keepalive.stop)
        created = page.request.post(
            self.base_url + "/api/admin/cross-connects/class1/uplinks",
            data={"kind": "server", "far_end": "192.0.2.2", "vni": 4242},
        )
        self.assertTrue(created.ok)
        drawing = self.open_drawing(page)
        expect(drawing.get_by_role("button", name=re.compile("^Uplink VNI "))).to_be_visible()

        drawing.get_by_role("button", name=re.compile("^learner2's r1-eth1")).click()
        expect(page.get_by_role("menu", name="Actions for learner2's r1-eth1 on r1", exact=True)).to_be_visible()
        page.keyboard.press("Escape")
        drawing.get_by_role("button", name=re.compile("^Uplink VNI ")).click()
        expect(page.get_by_role("menu", name="Actions for class1's Uplink VNI 4242", exact=True)).to_be_visible()
        page.keyboard.press("Escape")
        drawing.get_by_role("button", name=re.compile("^class1:")).click()
        expect(page.get_by_role("menu", name="Actions for class1", exact=True)).to_be_visible()

    def test_a_hyphenated_group_member_line_menu_is_named_from_its_own_record(self) -> None:
        # A Group is a login, and a login name has no colon (MNIPLAB_USERS splits on one), so this one is hyphenated.
        users = patch.object(auth.settings, "users", self.USERS + ",team-a:lab12345:learner")
        users.start()
        self.addCleanup(users.stop)
        page = self.signed_in_as("instructor1", "instructor")
        registry.groups.assign("team-a", ["bgp-lab"])
        key = self.start_lab(page, "team-a", "bgp-lab")
        self.join(page, [{"key": key, "node": "r1", "interface": "r1-eth1"}])
        drawing = self.open_drawing(page)

        drawing.get_by_role("button", name=re.compile("^team-a's r1-eth1")).click()
        expect(page.get_by_role("menu", name="Actions for team-a's r1-eth1 on r1", exact=True)).to_be_visible()

    def test_connect_in_the_new_cross_connect_dialog_is_never_disabled_and_says_why_it_cannot_submit(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_lab(page, "learner3", "bgp-lab")
        page.get_by_role("tab", name="Cross-connects", exact=True).click()
        page.locator("#cross-connects-new").click()
        dialog = page.get_by_role("dialog", name="New Cross-connect", exact=True)
        expect(dialog).to_be_visible()
        confirm = dialog.get_by_role("button", name="Make Cross-connect", exact=True)
        expect(confirm).to_be_enabled()

        confirm.click()

        expect(page.locator("#membership-error")).to_have_text("Tick at least one External Interface.")
        expect(dialog).to_be_visible()

    def test_enter_or_connect_while_the_duplicate_check_has_failed_says_why_and_the_confirm_stays_enabled(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_lab(page, "learner3", "bgp-lab")
        page.get_by_role("tab", name="Cross-connects", exact=True).click()
        page.locator("#cross-connects-new").click()
        dialog = page.get_by_role("dialog", name="New Cross-connect", exact=True)
        page.route(
            "**/api/admin/cross-connects/preview",
            lambda route: route.fulfill(status=500, content_type="application/json", body='{"detail": "The check broke"}'),
        )
        dialog.get_by_role("checkbox", name="learner3 r1-eth1", exact=True).check()
        expect(page.locator("#membership-error")).to_have_text("The check broke")
        confirm = dialog.get_by_role("button", name="Make Cross-connect", exact=True)

        dialog.get_by_role("textbox", name="Cross-connect name", exact=True).press("Enter")
        expect(page.locator("#membership-error")).to_have_text(
            "Could not check for duplicates. Change a tick or the name to try again.")
        expect(confirm).to_be_enabled()

        confirm.click()
        expect(page.locator("#membership-error")).to_have_text(
            "Could not check for duplicates. Change a tick or the name to try again.")
        expect(dialog).to_be_visible()

    def test_enter_or_connect_while_the_duplicate_check_is_pending_says_to_wait(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_lab(page, "learner3", "bgp-lab")
        page.get_by_role("tab", name="Cross-connects", exact=True).click()
        page.locator("#cross-connects-new").click()
        dialog = page.get_by_role("dialog", name="New Cross-connect", exact=True)
        # The check is never answered, so it stays pending.
        page.route("**/api/admin/cross-connects/preview", lambda route: None)
        dialog.get_by_role("checkbox", name="learner3 r1-eth1", exact=True).check()
        expect(page.locator("#membership-review")).to_have_text("Checking for duplicates…")
        confirm = dialog.get_by_role("button", name="Make Cross-connect", exact=True)
        waiting = "Wait for the duplicate check to finish, then press it again."

        dialog.get_by_role("textbox", name="Cross-connect name", exact=True).press("Enter")
        expect(page.locator("#membership-error")).to_have_text(waiting)
        expect(confirm).to_be_enabled()

        confirm.click()
        expect(page.locator("#membership-error")).to_have_text(waiting)

    def test_the_sections_headings_sit_one_level_below_the_title_and_never_skip_one(self) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        self.start_and_join(page)
        self.start_lab(page, "learner3", "bgp-lab")
        self.open_drawing(page)

        levels = page.locator("#cross-connects-page").evaluate("""(root) => [
            ...root.querySelectorAll('h1, h2, h3, h4, h5, h6')
        ].filter(h => h.getClientRects().length > 0).map(h => Number(h.tagName.slice(1)))""")
        self.assertEqual(levels[0], 2, levels)
        for above, below in zip(levels, levels[1:]):
            self.assertLessEqual(below, above + 1, levels)
        expect(page.get_by_role("heading", name="Not connected", exact=True, level=2)).to_be_visible()
        expect(page.get_by_role("heading", name="class1 · Details", exact=True, level=2)).to_be_visible()


class SingleLabModeTabstripTests(LiveServerCase):
    """In Single-Lab Mode the strip stays hidden."""

    def test_the_tabstrip_stays_hidden(self) -> None:
        with self.signed_in_page(role="instructor") as page:
            self.assertFalse(page.locator("#lab-tabstrip").is_visible())

    def test_there_is_no_cross_connects_tab(self) -> None:
        with self.signed_in_page(role="instructor") as page:
            expect(page.locator("#lab-tab-cross-connects")).to_have_count(0)


class SessionsAndTerminalsTests(MultiLabBrowserCase):
    """The Sessions & Terminals subtab: every signed-in Session and every
    open Terminal, each with its own force-out control."""

    def test_group_sessions_are_identifiable_and_confirmed_logout_ends_the_target(
        self,
    ) -> None:
        page = self.signed_in_as("instructor1", "instructor")
        token = auth.create_session("learner1", "learner")
        auth.active_sessions[token]["nickname"] = "Sari"
        page.reload()
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        session = page.locator(
            f'#overview-connection-details details[data-session-id="{token}"]'
        )
        expect(session).to_contain_text("Sari")
        expect(session).to_contain_text(auth.active_sessions[token]["connection_code"])
        session.locator("summary").click()
        session.get_by_role("button", name="Sign out Session", exact=False).click()
        expect(page.locator("#confirm-modal")).to_be_visible()
        page.locator("#confirm-ok").click()
        expect(session).to_have_count(0)
        self.assertNotIn(token, auth.active_sessions)

    def test_the_terminals_list_shows_open_terminals_and_close_ends_them(self) -> None:
        import time
        from unittest.mock import AsyncMock
        from mniplab.webserver.services import Terminal, TerminalService

        term = Terminal(
            id="fake-term-1",
            node="r1",
            client_id="browser-client",
            username="learner1",
            lab_key="fake-lab",
            terminal_fd=999999,
            child_pid=1,
            created_at=time.time(),
            last_activity=time.time(),
        )
        registry.terminal_service.terminals["fake-term-1"] = term
        registry.terminal_service.session_terminals["browser-client"].add("fake-term-1")
        reap = patch.object(TerminalService, "_reap_child", new=AsyncMock())
        reap.start()
        self.addCleanup(reap.stop)

        page: Page = self.signed_in_as("instructor1", "instructor")
        token = auth.create_session("learner1", "learner")
        term.client_id = token
        page.reload()
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        page.locator("#overview-connection-details .connection-session summary").click()
        row = page.locator("#overview-connection-details .terminal-row")
        expect(row.locator("td").first).to_have_text("r1")
        row.get_by_role("button", name="Close Terminal", exact=False).click()
        page.wait_for_selector("#confirm-modal", state="visible")
        page.locator("#confirm-ok").click()
        page.wait_for_selector(
            "#overview-connection-details .terminal-row", state="detached"
        )
        self.assertNotIn("fake-term-1", registry.terminal_service.terminals)

    def test_lab_choices_and_preview_cards_show_names_without_changing_ids(self) -> None:
        """Display catalog and draft names while preserving operational IDs."""
        page: Page = self.signed_in_as("instructor1", "instructor")
        dashboard = page.request.get(self.base_url + "/api/admin/dashboard").json()
        dashboard["example_names"] = {
            "ospf-lab": "OSPF Routing Lab",
            "authored-lesson": "Published <BGP> & Routes",
            "preview-draft": "Preview BGP Lesson",
        }
        for group in dashboard["groups"]:
            if group["name"] == "learner1":
                group["assignment"] = ["ospf-lab", "authored-lesson", "missing-lesson"]
            if group["name"] == "instructor1":
                group["lab"] = {"key": "abcd", "example": "preview-draft"}
        page.route("**/api/admin/dashboard", lambda route: route.fulfill(json=dashboard))
        page.evaluate("""async () => {
            const { refreshInstructorDashboard } = await import('/static/js/lab/instructor-dashboard.js');
            await refreshInstructorDashboard();
        }""")
        page.get_by_role("button", name="Inspect Group learner1", exact=True).click()
        self.assertEqual(page.locator("#dashboard-start-learner1 option").all_text_contents(), [
            "OSPF Routing Lab", "Published <BGP> & Routes", "missing-lesson"
        ])
        page.locator("#dashboard-start-learner1").select_option("authored-lesson")
        self.assertEqual(page.locator("#dashboard-start-learner1").input_value(), "authored-lesson")
        page.get_by_role("button", name="Inspect Group instructor1", exact=True).click()
        guide = page.locator("article[data-group='instructor1'] .group-card-lab")
        self.assertEqual(guide.text_content(), "Preview BGP Lesson")
        href = guide.get_attribute("href")
        assert href is not None
        self.assertIn("example=preview-draft", href)
        page.evaluate("""async () => {
            const { rememberLab } = await import('/static/js/lab/lifecycle.js');
            rememberLab({running: true, key: 'abcd', example: 'authored-lesson',
                example_name: 'Published <BGP> & Routes'});
        }""")
        self.assertEqual(page.locator("#lab-name").text_content(), "Published <BGP> & Routes")
        self.assertEqual(page.evaluate("""async () => {
            const { getCurrentLabName } = await import('/static/js/utils/dom.js');
            return getCurrentLabName();
        }"""), "authored-lesson")
