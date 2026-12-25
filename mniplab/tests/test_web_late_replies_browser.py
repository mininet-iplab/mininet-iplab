"""Service panels when a slow poll's reply lands after a newer one.

Each panel polls, and rereads after an action. A poll sent before the action
can be answered after it; what it says is out of date and must not be drawn.
"""

import json
from typing import Any

import pytest

from mniplab.tests.browser import HeldReply, LiveServerCase, Page, Route, expect

pytestmark = pytest.mark.browser_services


class LateReplyTests(LiveServerCase):
    """The newest request decides what a panel shows, whatever order the replies land in."""

    @staticmethod
    def answer(page: Page, url: str, state: dict[str, Any]) -> None:
        """Answer every request to ``url`` with what ``state`` holds when it is asked."""
        def reply(route: Route) -> None:
            route.fulfill(content_type="application/json", body=json.dumps(state))
        page.route(url, reply)

    @staticmethod
    def hold(page: Page, url: str, old: dict[str, Any]) -> HeldReply:
        """Hold the next GET to ``url``; its reply is ``old``, whatever the state becomes."""
        return HeldReply(page, url, json.dumps(old))

    def open_dns(self, page: Page, stats: dict[str, Any], status: dict[str, Any]) -> None:
        """Open the DNS panel of dns1, which hosts example.com, on faked replies."""
        self.answer(page, "**/dns/**", {})
        self.answer(page, "**/dns/nodes", {"nodes": [{"node": "dns1", "zones": ["example.com."]}]})
        self.answer(page, "**/dns/dns1/stats", stats)
        self.answer(page, "**/dns/dns1/zones/*/status", status)
        page.evaluate("""async () => {
            const { appState } = await import('/static/js/state/app-state.js');
            appState.labKey = 'fake';
            (await import('/static/js/dns/dns-panel.js')).openDnsPanel('dns1');
        }""")

    def test_a_slow_poll_does_not_bring_back_reset_dns_counters(self) -> None:
        stats: dict[str, Any] = {"stats": {"server-operation": {"query": 42}}}
        with self.signed_in_page(wait_for_topology=False) as page:
            page.clock.install()
            self.open_dns(page, stats, {"serial": 1, "status": {}})
            volume = page.locator("#dns-stat-query-volume")
            expect(volume).to_have_text("42")
            poll = self.hold(page, "**/dns/dns1/stats", {"stats": {"server-operation": {"query": 42}}})
            page.clock.run_for(10_000)
            poll.wait()

            stats["stats"] = {"server-operation": {"query": 0}}
            page.locator("#dns-stats-reset").click()
            expect(volume).to_have_text("0")
            poll.release()

            # Read once: the next poll would put a wrong count right again.
            self.assertEqual(volume.inner_text(), "0")

    def test_a_slow_poll_does_not_bring_back_an_older_zone_serial(self) -> None:
        status: dict[str, Any] = {"serial": 1, "status": {}}
        with self.signed_in_page(wait_for_topology=False) as page:
            page.clock.install()
            self.open_dns(page, {"stats": {}}, status)
            serial = page.locator("#dns-status-serial")
            expect(serial).to_have_text("1")
            poll = self.hold(page, "**/dns/dns1/zones/*/status", {"serial": 1, "status": {}})
            page.clock.run_for(10_000)
            poll.wait()

            status["serial"] = 2
            page.clock.run_for(10_000)
            expect(serial).to_have_text("2")
            poll.release()

            # Read once: the next poll would put a wrong serial right again.
            self.assertEqual(serial.inner_text(), "2")

    def test_rules_read_at_opening_do_not_replace_a_rule_added_since(self) -> None:
        added = {"rules": [{"subnet": "10.0.0.0/24", "action": "allow"}]}
        with self.signed_in_page(wait_for_topology=False) as page:
            self.answer(page, "**/resolver/**", added)
            opening = self.hold(page, "**/resolver/access", {"rules": []})
            page.evaluate("""async () => {
                const { appState } = await import('/static/js/state/app-state.js');
                appState.labKey = 'fake';
                (await import('/static/js/resolver/resolver-panel.js')).openResolverPanel('res1');
            }""")
            opening.wait()

            page.locator("#resolver-tab-access").click()
            page.locator("#resolver-access-subnet").fill("10.0.0.0/24")
            page.locator("#resolver-access-submit").click()
            rows = page.locator("#resolver-access-tbody tr")
            expect(rows).to_contain_text(["10.0.0.0/24"])
            opening.release()

            expect(rows).to_contain_text(["10.0.0.0/24"], timeout=1000)

    def test_a_poll_that_fails_late_shows_no_error_over_newer_numbers(self) -> None:
        stats: dict[str, Any] = {"stats": {"server-operation": {"query": 1}}}
        held: list[Route] = []
        with self.signed_in_page(wait_for_topology=False) as page:
            page.clock.install()
            self.open_dns(page, stats, {"serial": 1, "status": {}})
            volume = page.locator("#dns-stat-query-volume")
            expect(volume).to_have_text("1")
            page.route("**/dns/dns1/stats", lambda route: held.append(route), times=1)
            with page.expect_request("**/dns/dns1/stats"):
                page.clock.run_for(10_000)

            stats["stats"] = {"server-operation": {"query": 2}}
            page.clock.run_for(10_000)
            expect(volume).to_have_text("2")
            held[0].abort()
            page.wait_for_timeout(100)

            self.assertEqual(page.locator("#dns-stats-status").inner_text(), "")
