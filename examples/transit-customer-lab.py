#!/usr/bin/env python3
"""Transit Customer Lab: the customer side of a Lab-to-Lab eBGP class.

The customer (AS 64510) owns 198.51.100.0/24 and 2001:db8:200::/64, where
pc1 sits. Its border Router ce1 has an External Interface that
leaves the Lab. Alone, that Interface is down and the Lab runs as usual.
Once the Instructor connects it to a Cross-connect with a Transit ISP Lab, ce1
meets the ISP's isp1 (AS 64500) on 100.64.0.0/29 and 2001:db8:ffff::/64.

    pc1 ---- ce1 ---- (outside: the ISP's Lab)
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mininet.log import info
from mniplab import mnIPLab, parse_lab_args, run_lab


def build_network() -> mnIPLab:
    """Build the customer's two Nodes and ce1's External Interface."""
    net = mnIPLab(topo=None, autoSetMacs=True, controller=None)

    info('*** Add Routers\n')
    ce1 = net.addRouter('ce1', proto='BGP', frr_dir='./frr-config/transit-customer-lab/%(name)s')

    info('*** Add hosts\n')
    pc1 = net.addHost('pc1', defaultRoute='via 198.51.100.1',
                      defaultRoute6='via 2001:db8:200::1')

    info('*** Add links\n')
    net.addLink(pc1, ce1,
                params1={'ip': '198.51.100.10/24', 'ip6': '2001:db8:200::10/64'},
                params2={'ip': '198.51.100.1/24', 'ip6': '2001:db8:200::1/64'})

    info('*** Add the External Interface\n')
    net.addExternalInterface(ce1, params={'ip': '100.64.0.2/29', 'ip6': '2001:db8:ffff::2/64'})

    return net


if __name__ == '__main__':
    args = parse_lab_args('Transit Customer Lab')
    run_lab(build_network(),
            enable_web=args.enable_web,
            web_host=args.web_host,
            web_port=args.web_port, log_level=args.log_level)
