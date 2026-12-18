#!/usr/bin/env python3
"""Transit ISP Lab: the provider side of a Lab-to-Lab eBGP class.

The ISP (AS 64500) serves 203.0.113.0/24 and 2001:db8:100::/64 from srv1.
Its border Router isp1 has an External Interface that leaves the
Lab. Alone, that Interface is down and the Lab runs as usual. Once the
Instructor connects it to a Cross-connect with a Transit Customer Lab, isp1
meets the customer's ce1 (AS 64510) on 100.64.0.0/29 and 2001:db8:ffff::/64.

    srv1 ---- isp2 ---- isp1 ---- (outside: the customer's Lab)
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mininet.log import info
from mniplab import mnIPLab, parse_lab_args, run_lab


def build_network() -> mnIPLab:
    """Build the ISP's three Nodes and isp1's External Interface."""
    net = mnIPLab(topo=None, autoSetMacs=True, controller=None)

    info('*** Add Routers\n')
    isp1 = net.addRouter('isp1', proto='BGP', frr_dir='./frr-config/transit-isp-lab/%(name)s')
    isp2 = net.addRouter('isp2', frr_dir='./frr-config/transit-isp-lab/%(name)s')

    info('*** Add hosts\n')
    srv1 = net.addHost('srv1', defaultRoute='via 203.0.113.1',
                       defaultRoute6='via 2001:db8:100::1')

    info('*** Add links\n')
    net.addLink(srv1, isp2,
                params1={'ip': '203.0.113.10/24', 'ip6': '2001:db8:100::10/64'},
                params2={'ip': '203.0.113.1/24', 'ip6': '2001:db8:100::1/64'})
    net.addLink(isp2, isp1,
                params1={'ip': '10.50.0.2/30', 'ip6': '2001:db8:50::2/64'},
                params2={'ip': '10.50.0.1/30', 'ip6': '2001:db8:50::1/64'})

    info('*** Add the External Interface\n')
    net.addExternalInterface(isp1, params={'ip': '100.64.0.1/29', 'ip6': '2001:db8:ffff::1/64'})

    return net


if __name__ == '__main__':
    args = parse_lab_args('Transit ISP Lab')
    run_lab(build_network(),
            enable_web=args.enable_web,
            web_host=args.web_host,
            web_port=args.web_port, log_level=args.log_level)
