"""Unit tests for the validated values the Cross-connect plumbing takes: each is refused when it is not what the host may be handed."""

from __future__ import annotations

import unittest
from typing import Any, Callable, Iterable, Tuple

import pytest

from mniplab.constants import CROSS_CONNECT_PREFIX, MAX_INTF_NAME_LEN, VNI_MAX
from mniplab.crossconnect.values import (
    CrossConnectName, FarEnd, HostEnd, MemberAddress, Mtu, UplinkSpec, Vni, host_end_name, is_host_end,
)


class ValueCase(unittest.TestCase):
    """Checks a value type against a table of accepted and refused inputs."""

    def check(self, make: Callable[[Any], Any], accepted: Iterable[Tuple[Any, Any]], refused: Iterable[Tuple[Any, str]]) -> None:
        """Assert each accepted input makes its value and each refused input raises its message.

        Args:
            make: The type, or a function that makes the value from one input.
            accepted: ``(input, expected value)`` pairs.
            refused: ``(input, message pattern)`` pairs.
        """
        for given, expected in accepted:
            with self.subTest(accepted=given):
                self.assertEqual(make(given), expected)
        for given, message in refused:
            with self.subTest(refused=given), self.assertRaisesRegex(ValueError, message):
                make(given)


@pytest.mark.unit
class CrossConnectNameTests(ValueCase):
    """A name is short, lowercase, and fits behind the bridge prefix."""

    def test_only_short_lowercase_names_with_digits_and_hyphens_that_fit_behind_the_prefix_are_accepted(self) -> None:
        longest = 'a' * (MAX_INTF_NAME_LEN - len(CROSS_CONNECT_PREFIX))
        self.check(
            CrossConnectName,
            [(name, name) for name in ('a', 'lab1', 'peer-1', 'x-y-z', longest)],
            [(name, 'lowercase letters, digits and hyphens') for name in ('Lab', 'my_net', '-net', '', 'a b', 'ab.c')]
            + [(longest + 'a', 'is too long: at most 12 characters')]
            + [(name, 'lowercase letters, digits and hyphens') for name in ('web\n', 'we\nb', '\nweb')],
        )


@pytest.mark.unit
class HostEndTests(ValueCase):
    """A host-side end is ``<key>-xi<N>`` in the Lab key's grammar, named and recognised in one place."""

    def test_only_a_key_then_xi_and_an_index_is_a_host_end(self) -> None:
        self.check(
            HostEnd,
            [(name, name) for name in ('ab12-xi0', 'k-xi10', 'abcdef-xi3')],
            [(name, 'not the host-side end') for name in ('abcdefg-xi0', 'ab12-xi', 'ab12-eth0', 'AB-xi0', '', 'ab12-xi0; ls', 'ab12-xi0\n')],
        )

    def test_the_namer_and_the_recogniser_agree(self) -> None:
        self.assertEqual(host_end_name('ab12', 3), 'ab12-xi3')
        self.assertTrue(is_host_end(host_end_name('ab12', 3)))
        self.assertFalse(is_host_end('ab12-xi3x'))


@pytest.mark.unit
class VniTests(ValueCase):
    """A VNI is 1 to 16777215."""

    def test_only_a_number_in_range_is_a_vni(self) -> None:
        self.check(Vni, [(n, n) for n in (1, 4242, VNI_MAX)], [(n, f'between 1 and {VNI_MAX}') for n in (0, -1, VNI_MAX + 1)])


@pytest.mark.unit
class MtuTests(ValueCase):
    """An MTU is from the Uplink floor to the standard 1500."""

    def test_only_a_number_from_the_floor_to_1500_is_an_mtu(self) -> None:
        self.check(Mtu, [(n, n) for n in (1280, 1430, 1500)], [(n, 'between 1280 and 1500') for n in (0, 1279, 1501, 9000)])


@pytest.mark.unit
class MemberAddressTests(ValueCase):
    """A member address is an IPv4 or IPv6 address in its normal form, whether or not a prefix length came with it."""

    def test_an_address_is_normalised_and_loses_its_prefix_length(self) -> None:
        self.check(
            MemberAddress,
            [('10.77.0.1', '10.77.0.1'), ('10.77.0.1/24', '10.77.0.1'), ('2001:DB8:0::1/64', '2001:db8::1'), ('2001:db8::1', '2001:db8::1')],
            [(text, 'does not appear to be') for text in ('', 'router', '10.77.0', '10.77.0.1; ls', '10.77.0.256')]
            + [(text, 'scope') for text in ('fe80::1%eth0', '2001:db8::1%x }; add table y/64')],
        )

    def test_the_family_is_read_from_the_address(self) -> None:
        self.assertFalse(MemberAddress('10.77.0.1').ipv6)
        self.assertTrue(MemberAddress('2001:db8::1/64').ipv6)


@pytest.mark.unit
class FarEndTests(ValueCase):
    """A far end is an address in its normal form and a UDP port, and settles its Uplink's MTU."""

    def test_an_address_and_a_port_in_range_make_a_far_end(self) -> None:
        self.check(
            lambda given: FarEnd(*given),
            [(('192.0.2.2', 4789), ('192.0.2.2', 4789)), (('2001:DB8:0::2', 1), ('2001:db8::2', 1)), (('192.0.2.2', 65535), ('192.0.2.2', 65535))],
            [(('far', 4789), "The far end 'far' is not an IPv4 or IPv6 address"), (('192.0.2.2/24', 4789), 'is not an IPv4 or IPv6'),
             (('fe80::2%eth0', 4789), "The far end 'fe80::2%eth0' has a scope"), (('2001:db8::2%$(reboot)', 4789), 'has a scope'),
             (('192.0.2.2', 0), 'UDP port must be between 1 and 65535'), (('192.0.2.2', 65536), 'UDP port must be between 1 and 65535')],
        )

    def test_the_default_mtu_is_1450_over_ipv4_and_1430_over_ipv6(self) -> None:
        self.assertEqual(FarEnd('192.0.2.2', 4789).mtu(None), 1450)
        self.assertEqual(FarEnd('2001:db8::2', 4789).mtu(None), 1430)

    def test_a_requested_mtu_is_held_between_the_floor_and_what_the_far_ends_path_carries(self) -> None:
        self.check(
            FarEnd('192.0.2.2', 4789).mtu,
            [(1280, 1280), (1450, 1450)],
            [(1279, 'between 1280 and 1450 for this far end'), (1451, 'between 1280 and 1450 for this far end')],
        )
        self.check(FarEnd('2001:db8::2', 4789).mtu, [(1430, 1430)], [(1431, 'between 1280 and 1430 for this far end')])


@pytest.mark.unit
class UplinkSpecTests(ValueCase):
    """An Uplink's local address is normalised and of the far end's family."""

    def test_a_local_address_of_the_far_ends_family_is_kept_in_its_normal_form(self) -> None:
        far = FarEnd('2001:db8::2', 4789)

        spec = UplinkSpec(Vni(4242), far, Mtu(1430), '2001:DB8:0::1')

        self.assertEqual(spec.local, '2001:db8::1')
        self.assertIsNone(UplinkSpec(Vni(4242), far, Mtu(1430)).local)

    def test_a_local_address_of_the_other_family_or_no_address_is_refused(self) -> None:
        for local in ('192.0.2.1', 'here'):
            with self.subTest(local=local), self.assertRaises(ValueError):
                UplinkSpec(Vni(4242), FarEnd('2001:db8::2', 4789), Mtu(1430), local)
