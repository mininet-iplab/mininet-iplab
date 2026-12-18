"""Unit tests for the config snippets an equipment Uplink's far end is given: every template renders every field.

The snippets are rendered from fixed templates, one per device, and each
carries the VNI, UDP port, local and remote VTEP addresses and MTU. The tests
fill every field with a distinct value, so a template that drops one shows.
They also check what a paste does on the device: the interface is named from
the VNI, the device's firewall opens to this server alone, and an IPv6 far end
asks for outer UDP checksums.
"""

import unittest
from typing import Dict, List, Optional

import pytest

from mniplab.webserver import uplink_snippets

#: The far end's address: an IPv6 one, so the address family is exercised too.
FAR_END = '2001:db8:55::2'
#: This server's Uplink address, the remote end the far device is given.
REMOTE = '203.0.113.7'
#: An IPv4 far end, paired with :data:`REMOTE` where the address family matters.
FAR_END_V4 = '198.51.100.2'
#: An IPv6 server address, paired with :data:`FAR_END` where the address family matters.
REMOTE_V6 = '2001:db8:ffff::7'
#: The VNI and the interface name the snippets give it.
VNI = 77123
NAME = 'mn-vx77123'


def _render(
    remote: Optional[str] = REMOTE, far_end: str = FAR_END, vni: int = VNI,
) -> List[Dict[str, str]]:
    """Render every device's snippet for one Uplink with distinct values in every field."""
    return uplink_snippets.render(vni=vni, port=14789, far_end=far_end, mtu=1430, remote=remote)


def _text(device: str, *, remote: Optional[str] = REMOTE, far_end: str = FAR_END, vni: int = VNI) -> str:
    """Return one device's rendered snippet text for an Uplink with these ends and VNI."""
    rendered = _render(remote=remote, far_end=far_end, vni=vni)
    return next(snippet['text'] for snippet in rendered if snippet['device'] == device)


@pytest.mark.unit
class SnippetDevicesTests(unittest.TestCase):
    """The snippets offered: Linux, MikroTik RouterOS 7 and the generic sheet, in that order."""

    def test_the_devices_are_linux_routeros_and_generic_in_that_order(self) -> None:
        self.assertEqual(
            [(snippet['device'], snippet['label']) for snippet in _render()],
            [('linux', 'Linux with iproute2'), ('routeros', 'MikroTik RouterOS 7'),
             ('generic', 'Generic static-peer VXLAN')],
        )


@pytest.mark.unit
class SnippetFieldsTests(unittest.TestCase):
    """Every device's template renders the VNI, the port, both VTEP addresses and the MTU."""

    def test_every_template_renders_every_field(self) -> None:
        for snippet in _render():
            with self.subTest(device=snippet['device']):
                text = snippet['text']
                self.assertIn('77123', text)
                self.assertIn('14789', text)
                self.assertIn(FAR_END, text)
                self.assertIn(REMOTE, text)
                self.assertIn('1430', text)

    def test_the_remote_end_is_a_placeholder_when_this_server_has_no_uplink_address(self) -> None:
        for snippet in _render(remote=None):
            with self.subTest(device=snippet['device']):
                self.assertIn(uplink_snippets.UNSET_REMOTE, snippet['text'])
                self.assertNotIn(REMOTE, snippet['text'])

    def test_the_linux_snippet_sets_the_udp_port_explicitly(self) -> None:
        linux = _render()[0]['text']

        self.assertIn('dstport 14789', linux)

    def test_the_routeros_snippet_sets_the_port_and_mtu_explicitly(self) -> None:
        routeros = _render()[1]['text']

        self.assertIn('port=14789', routeros)
        self.assertIn('mtu=1430', routeros)


@pytest.mark.unit
class InterfaceNameTests(unittest.TestCase):
    """Each snippet names its interface after the VNI, so a second Uplink on one device gets its own."""

    def test_no_snippet_keeps_the_fixed_name(self) -> None:
        for snippet in _render():
            with self.subTest(device=snippet['device']):
                self.assertNotIn('mininet-vx', snippet['text'])

    def test_the_linux_and_routeros_snippets_name_every_command_interface_from_the_vni(self) -> None:
        for device, prefix in (('linux', 'ip link'), ('routeros', '/interface vxlan')):
            with self.subTest(device=device):
                commands = [line for line in _text(device).splitlines() if line.strip().startswith(prefix)]
                first = _text(device, vni=4211)
                second = _text(device, vni=4212)

                self.assertEqual(len(commands), 2)
                for command in commands:
                    self.assertIn(NAME, command)
                self.assertIn('mn-vx4211', first)
                self.assertNotIn('mn-vx4212', first)
                self.assertIn('mn-vx4212', second)
                self.assertNotIn('mn-vx4211', second)

    def test_the_longest_vni_keeps_the_name_within_the_linux_limit(self) -> None:
        linux = _text('linux', vni=16777215)
        name = linux.split('ip link add ', 1)[1].split(' ', 1)[0]

        self.assertEqual(name, 'mn-vx16777215')
        self.assertLessEqual(len(name), 15)


@pytest.mark.unit
class LinuxSnippetTests(unittest.TestCase):
    """The Linux snippet chains its commands so a refused first step stops the rest, and notes the host firewall."""

    def test_the_add_and_the_up_are_chained_with_and(self) -> None:
        self.assertIn(f'dstport 14789 nolearning &&\n  ip link set {NAME} mtu 1430 up', _text('linux'))

    def test_the_host_firewall_is_noted_but_no_rule_is_added(self) -> None:
        linux = _text('linux')

        self.assertIn("The host's firewall must accept UDP 14789 from 203.0.113.7", linux)
        self.assertNotIn('iptables', linux)
        self.assertNotIn('nft', linux)


@pytest.mark.unit
class RouterOSSnippetTests(unittest.TestCase):
    """The RouterOS snippet runs its commands as one script block, so a refused step aborts the rest."""

    def test_the_commands_sit_in_one_block_in_order_with_the_vxlan_first(self) -> None:
        lines = _text('routeros').splitlines()
        commands = lines[lines.index('{') + 1:lines.index('}')]

        self.assertEqual(len(commands), 3)
        self.assertTrue(commands[0].startswith('/interface vxlan add '))
        self.assertTrue(commands[1].startswith('/interface vxlan vteps add '))
        self.assertRegex(commands[2], r'^/ip(v6)? firewall filter add ')

    def test_the_comments_stay_outside_the_block(self) -> None:
        lines = _text('routeros').splitlines()
        outside = lines[:lines.index('{')] + lines[lines.index('}') + 1:]

        self.assertTrue(all(line.startswith('#') for line in outside))

    def test_the_vxlan_and_vteps_commands_use_the_named_interface(self) -> None:
        routeros = _text('routeros')

        self.assertIn(f'/interface vxlan add name={NAME} vni=77123 port=14789 mtu=1430 local-address={FAR_END}',
                      routeros)
        self.assertIn(f'/interface vxlan vteps add interface={NAME} remote-ip={REMOTE}', routeros)

    def test_each_far_end_family_opens_its_input_chain_to_this_server_alone(self) -> None:
        for chain, far_end, remote in (('/ip', FAR_END_V4, REMOTE), ('/ipv6', FAR_END, REMOTE_V6)):
            with self.subTest(chain=chain):
                self.assertIn(
                    f'{chain} firewall filter add chain=input protocol=udp src-address={remote} dst-port=14789 '
                    'action=accept place-before=[:pick [find chain=input] 0]',
                    _text('routeros', far_end=far_end, remote=remote),
                )

    def test_no_firewall_line_places_its_rule_by_item_number(self) -> None:
        self.assertNotRegex(_text('routeros'), r'place-before=(?!\[:pick \[find chain=input\] 0\])')

    def test_only_an_ipv6_far_end_asks_the_vxlan_for_outer_udp_checksums(self) -> None:
        v6 = _text('routeros', far_end=FAR_END, remote=REMOTE_V6)
        v4 = _text('routeros', far_end=FAR_END_V4, remote=REMOTE)

        self.assertIn(f'local-address={FAR_END} checksum=yes', v6)
        self.assertIn('IPv6 needs a non-zero outer UDP checksum, which RouterOS does not send by default', v6)
        self.assertNotIn('checksum=', v4)
        self.assertNotIn('non-zero outer UDP checksum', v4)


@pytest.mark.unit
class GenericSheetTests(unittest.TestCase):
    """The generic sheet lists the firewall opening and the outer checksum requirement for IPv6."""

    def test_the_sheet_lists_the_firewall_opening(self) -> None:
        self.assertIn('accept UDP 14789 from 203.0.113.7', _text('generic'))

    def test_the_sheet_lists_the_outer_checksum_requirement_for_an_ipv6_underlay(self) -> None:
        self.assertIn('non-zero when the underlay is IPv6', _text('generic'))


@pytest.mark.unit
class PlaceholderTests(unittest.TestCase):
    """With no Uplink address set on the server, the firewall lines carry the placeholder too."""

    def test_the_firewall_lines_carry_the_placeholder_when_no_uplink_address_is_set(self) -> None:
        unset = uplink_snippets.UNSET_REMOTE

        self.assertIn(f'src-address={unset} dst-port=14789', _text('routeros', remote=None))
        self.assertIn(f'accept UDP 14789 from {unset}', _text('linux', remote=None))
        self.assertIn(f'accept UDP 14789 from {unset}', _text('generic', remote=None))


@pytest.mark.unit
class SnippetCitationTests(unittest.TestCase):
    """Each device's snippet cites the documentation it was written from."""

    def test_each_snippet_cites_the_documentation_it_was_written_from(self) -> None:
        cited = {snippet['device']: snippet['text'] for snippet in _render()}

        self.assertIn('https://man7.org/linux/man-pages/man8/ip-link.8.html', cited['linux'])
        self.assertIn('https://help.mikrotik.com/docs/display/ROS/VXLAN', cited['routeros'])
        self.assertIn('https://www.rfc-editor.org/rfc/rfc7348', cited['generic'])
