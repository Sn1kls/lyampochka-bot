import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import export_volyn_queues as export

VPN_ON = """Routing tables

Internet:
Destination        Gateway            Flags               Netif Expire
default            link#27            UCSg                utun7
default            192.168.0.1        UGScIg              en0
10.8.0/24          link#27            UCS                 utun7
"""


@pytest.mark.parametrize(
    ("routes", "interface"),
    [
        (VPN_ON, "en0"),
        ("default 192.168.0.1 UGScg en7\ndefault 192.168.0.1 UGScIg en0\n", "en7"),
        ("default link#27 UCSg utun7\n", None),
        ("", None),
    ],
    ids=["vpn", "cable and wifi", "only a tunnel", "offline"],
)
def test_requests_go_through_the_macs_own_interface(routes: str, interface: str | None) -> None:
    assert export.own_interface(routes) == interface
