import json
import re
import requests
from netmiko import ConnectHandler


class LabClient:
    BASE_URL = "https://www.peeringdb.com/api"
    def __init__(self, devices_file="devices.json"):
        with open(devices_file) as f:
            self.devices = json.load(f)

    def _get_device_params(self, name):
        if name not in self.devices:
            raise ValueError(f"Device {name} not found in devices file")
        return self.devices[name]

    def _connect(self, name):
        dev = self._get_device_params(name)
        conn = ConnectHandler(
            device_type=dev.get("device_type", "arista_eos"),
            host=dev["host"],
            port=dev.get("port", 22),
            username=dev["username"],
            password=dev["password"],
            global_cmd_verify=False,
        )
        conn.enable()
        conn.set_base_prompt()
        return conn

    # -----------------------------
    # Read / show commands
    # -----------------------------
    def read_command(self, name, command):
        conn = self._connect(name)
        output = conn.send_command(command)
        conn.disconnect()
        return output

    def read_command_json(self, name, command):
        """Return JSON parsed output"""
        output = self.read_command(name, command)
        try:
            return json.loads(output)
        except Exception as e:
            raise ValueError(f"Failed to parse JSON: {e}\nOutput: {output}")

    # -----------------------------
    # Interface checks
    # -----------------------------
    def check_interfaces_up(self, name):
        """
        Retrieve operational interface status for a given device.   

        Args:
            name (str): Logical device name (as defined in devices.json).   

        Returns:
            dict: Mapping of interface name → tuple:
                (description: str, linkStatus: str, lineProtocolStatus: str)    

                Example:
                {
                    "Eth1": ("to-isp1", "connected", "up"),
                    "Ethernet2": ("to-ixp", "notconnect", "down")
                }   

        Notes:
            - `linkStatus` corresponds to the physical layer (cable/port state).
            - `lineProtocolStatus` corresponds to the data-link layer (protocol).
            - Both must be "connected"/"up" to be considered ready for BGP peering.
            - Useful for pre-checks before enabling peering over interfaces.
        """
        data = self.read_command_json(name, "show interfaces status | json")
        result = {}
        for intf, details in data.get("interfaceStatuses", {}).items():
            description = details.get("description")
            linkStatus = details.get("linkStatus")
            lineProtocolStatus = details.get("lineProtocolStatus")
            result[intf] = (description, linkStatus, lineProtocolStatus)    

        return result

    def get_bgp_paths(self, name, prefix):
        """
        Retrieve all BGP paths for a given prefix from a device.

        Args:
            name (str): Logical device name (as defined in devices.json).
            prefix (str): IPv4 prefix to query (host prefix expected, e.g. "100.101.102.103").

        Returns:
            list of dict: Each element describes one BGP path learned for the prefix.
                Fields:
                    - peer (str): BGP neighbor IP address that advertised this path.
                    - peer_router_id (str): BGP Router-ID of the advertising peer.
                    - as_path (str): The AS path string for the route.
                        * Ordered list of ASNs the prefix traversed.
                        * Used for loop prevention and bestpath selection (shortest is preferred).
                        * At an IXP, you should expect a shorter AS path compared to transit peers.
                    - valid (bool): Whether the path is considered valid by BGP.
                    - active (bool): Whether the path is the bestpath.
                    - in_rib (bool): True if the path is installed in the RIB (same as `active`).

                Example:
                [
                    {
                        "peer": "100.100.1.2",
                        "peer_router_id": "100.100.2.1",
                        "as_path": "45009 101 60900 18229",
                        "valid": True,
                        "active": True,
                        "in_rib": True
                    },
                    {
                        "peer": "100.200.1.2",
                        "peer_router_id": "100.200.4.1",
                        "as_path": "101 60900 65004 65005 18229",
                        "valid": True,
                        "active": False,
                        "in_rib": False
                    }
                ]

        Notes:
            - Multiple BGP peers may advertise the same prefix; this method
              returns all candidate paths.
            - The "active" and "in_rib" flags indicate which path is installed
              into the routing table (only one path per prefix per VRF).
            - The "as_path" value is key to detecting whether routes are learned
              directly or indirectly via a transit provider (longer path).
            - Useful for debugging bestpath selection, validating peering
              relationships, and confirming reachability.
        """
        def query(pfx):
            return self.read_command_json(name, f"show bgp ipv4 unicast {pfx} | json")

        # First try as given
        data = query(prefix)

        # If nothing found, retry without mask
        vrf = data.get("vrfs", {}).get("default", {})
        if not vrf.get("bgpRouteEntries") and "/" in prefix:
            base_ip = prefix.split("/")[0]
            data = query(base_ip)

        results = []
        vrf = data.get("vrfs", {}).get("default", {})
        for pfx, entry in vrf.get("bgpRouteEntries", {}).items():
            for path in entry.get("bgpRoutePaths", []):
                results.append({
                    "prefix": pfx,
                    "as_path": path.get("asPathEntry", {}).get("asPath"),
                    "next_hop": path.get("nextHop"),
                    "origin": path.get("routeType", {}).get("origin"),
                    "peer_ip": path.get("peerId"),
                })

        return results

    # -----------------------------
    # BGP Configuration
    # -----------------------------
    def configure_bgp_neighbor(self, name, neighbor_ip, remote_as, activate_af=True, networks=None):
        """
        Configure a BGP neighbor on a given lab device.

        This method enters configuration mode on the target device and sets up
        a BGP neighbor relationship. It supports enabling the IPv4 address-family
        and advertising one or more local networks.

        Args:
            name (str): Logical device name (must exist in self.devices with ASN defined).
            neighbor_ip (str): The IPv4 address of the BGP neighbor.
            remote_as (int): The remote Autonomous System Number (ASN) of the neighbor.
            activate_af (bool, optional): If True, enter 'address-family ipv4' context
                and issue 'neighbor <ip> activate'. Default is True.
            networks (str | list[str], optional): One or more prefixes (e.g. "100.10.1.0/24")
                to advertise under the BGP IPv4 address-family. Defaults to None.

        Returns:
            str: Raw CLI output captured after applying the configuration.

        Example:
            >>> configure_bgp_neighbor(
            ...     name="myRouter01",
            ...     neighbor_ip="10.10.10.10",
            ...     remote_as=10000,
            ...     networks=["5.4.3.0/24", "1.2.3.0/24"]
            ... )
            # Applies:
            #   router bgp 65001
            #   neighbor 10.10.10.10 remote-as 10000
            #   address-family ipv4
            #     neighbor 10.10.10.10 activate
            #     network 5.4.3.0/24
            #     network 1.2.3.0/24

        MCP Usage:
            The MCP server can call this method to dynamically bring up BGP peering
            sessions between lab devices or between lab devices and external peers.
            Useful for automation workflows like:
                - Advertising test networks into a simulated Internet
                - Verifying route propagation across peers
        """
        conn = self._connect(name)
        conn.write_channel("configure terminal\n")
        conn.read_until_pattern(r"\(config\)#")

        cmds = [
            f"router bgp {self.devices[name]['asn']}",
            f"neighbor {neighbor_ip} remote-as {remote_as}"
        ]
        if activate_af:
            cmds.append("address-family ipv4")
            cmds.append(f"neighbor {neighbor_ip} activate")
            if networks:
                for net in (networks if isinstance(networks, list) else [networks]):
                    cmds.append(f"network {net}")

        for cmd in cmds:
            conn.write_channel(cmd + "\n")
            conn.read_until_pattern(r"\(config.*\)#")

        conn.write_channel("end\n")
        conn.read_until_pattern(r"#")
        output = conn.read_channel()
        conn.disconnect()
        return output


    # -----------------------------
    # Check if ready for peering
    # -----------------------------
    def check_if_interface_ready(self, name, intf_name):
        """
        Check whether a given interface on a device is ready for peering.

        Args:
            name (str): Logical device name (as defined in devices.json).
            intf_name (str): The interface to check (e.g., "Ethernet1").

        Returns:
            tuple(bool, str):
                - readiness flag (True/False)
                - human-readable message about the interface state

        Logic:
            - Retrieves interface operational data via `show interfaces status | json`.
            - Looks up the target interface and inspects:
                * linkStatus  → Physical link status ("connected" means carrier up).
                * lineProtocolStatus → Protocol status ("up" means protocol up).
            - If both are good, the interface is considered "ready" for use.

        Example:
            >>> check_ix_interface_ready("Router1", "Ethernet1")
            (True, "Interface Ethernet1 is ready")

        Notes for MCP integration:
            - This is a prerequisite check before enabling a BGP peering session
              over an interface.
            - Ensures the interface is physically and logically operational.
            - Does not validate IP addressing, VLAN configuration, or BGP session state.
              These should be checked separately.
            - A typical peering workflow is:
                1. Ensure interface is UP/UP (this function).
                2. Confirm the BGP session comes up with the peer (via get_bgp_summary).
                3. Verify prefixes are exchanged and AS paths are valid (via get_bgp_paths).
        """
        interfaces = self.check_interfaces_up(name)
        intf_status = interfaces.get(intf_name)
        if not intf_status:
            return False, f"Interface {intf_name} not found"
        desc, status, proto = intf_status
        if status.lower() == "connected" and proto.lower() == "up":
            return True, f"Interface {intf_name} is ready"
        else:
            return False, f"Interface {intf_name} not ready (status={status}, proto={proto})"


    def is_ip_reachable(self, name: str, target_ip: str, count: int = 5, source_interface: str = None):
        """
        Test reachability from a given device to a target IP using ping.

        Args:
            name (str): Device name in the lab (must exist in self.devices).
            target_ip (str): The IP address to ping.
            count (int, optional): Number of echo requests to send. Defaults to 5.
            source_interface (str, optional): source interface name to use for ping. Defaults to None.

        Returns:
            tuple(bool, dict): 
                - bool: True if reachable, False otherwise.
                - dict: {
                    "raw_output": str,   # Full CLI output
                    "tx": int,           # Packets transmitted
                    "rx": int,           # Packets received
                    "loss_pct": float,   # Packet loss percentage
                    "rtt": { "min": float, "avg": float, "max": float, "mdev": float }
                  }
        """
        conn = self._connect(name)
        cmd = f"ping {target_ip} repeat {count}"
        if source_interface:
            cmd = f"ping {target_ip} source {source_interface} repeat {count}"

        output = conn.send_command(cmd, expect_string=r"#")
        conn.disconnect()

        # Defaults
        result = {"raw_output": output, "tx": 0, "rx": 0, "loss_pct": 100.0, "rtt": {}}
        reachable = False

        # Parse tx/rx/loss
        m_stats = re.search(r"(\d+) packets transmitted, (\d+) received, (\d+)% packet loss", output)
        if m_stats:
            tx, rx, loss = map(int, m_stats.groups())
            result["tx"], result["rx"], result["loss_pct"] = tx, rx, loss
            reachable = rx > 0

        # Parse RTTs
        m_rtt = re.search(r"rtt min/avg/max/mdev = ([\d\.]+)/([\d\.]+)/([\d\.]+)/([\d\.]+)", output)
        if m_rtt:
            result["rtt"] = {
                "min": float(m_rtt.group(1)),
                "avg": float(m_rtt.group(2)),
                "max": float(m_rtt.group(3)),
                "mdev": float(m_rtt.group(4)),
            }

        return reachable, result

    def get_rtt(self, name: str, target_ip: str, count: int = 5, source_interface: str = None):
            """
            Return RTT (Round Trip Time) statistics to a target IP.

            Args:
                name (str): Device name in the lab.
                target_ip (str): Destination IP.
                count (int, optional): Number of packets. Defaults to 5.
                vrf (str, optional): VRF name. Defaults to None.
                source_interface (str, optional): Source interface. Defaults to None.

            Returns:
                dict or None:
                    - {"min": float, "avg": float, "max": float, "mdev": float} if reachable
                    - None if not reachable
                    - RTT values in ms
            """
            reachable, result = self.is_ip_reachable(name, target_ip, count, source_interface)
            if not reachable:
                return None
            return result.get("rtt", None)


    def find_peer_ips(self, name: str):
        """
        Retrieve all BGP neighbors from a device using structured JSON output.

        Args:
            name (str): Device name in the lab.

        Returns:
            list of dict: Each neighbor with details, for example:
                [
                  {
                    "ip": "100.10.1.2",
                    "asn": 16502,
                    "state": "Established",
                    "prefixes_received": 3,
                    "prefixes_sent": 2,
                    "link_type": "external",
                    "if_name": "Ethernet1",
                    "router_id": "100.10.2.1"
                  }
                ]
        """
        data = self.read_command_json(name, "show bgp neighbors | json")

        peers = []
        vrfs = data.get("vrfs", {})
        for vrf in vrfs.values():
            for peer in vrf.get("peerList", []):
                peers.append({
                    "ip": peer.get("peerAddress"),
                    "asn": int(peer.get("asn", 0)),
                    "state": peer.get("state"),
                    "prefixes_received": peer.get("prefixesReceived", 0),
                    "prefixes_sent": peer.get("prefixesSent", 0),
                    "link_type": peer.get("linkType"),
                    "if_name": peer.get("ifName"),
                    "router_id": peer.get("routerId"),
                })

        return peers


    def get_received_routes(self, name: str, peer_ip: str = None):
        """
        Retrieve BGP routes received by a device from a specific peer, or from all peers if none specified.

        Args:
            name (str): Name of the lab device (e.g., "myLabRouter01").
            peer_ip (str, optional): IP address of a BGP neighbor. If omitted, fetches routes from all peers.

        Returns:
            list of dict: Each item represents a peer and the routes received from it, e.g.:

            [
                {
                    "peer": "100.10.1.2",
                    "routes": [
                        {
                            "prefix": "50.50.50.0/24",
                            "next_hop": "100.10.1.2",
                            "active": True,
                            "valid": True,
                            "as_path": "65002 65003 65004 65005 16290 i",
                            "origin": "Igp"
                        },
                        ...
                    ]
                },
                ...
            ]

        Notes:
            - Automatically queries all BGP peers using `find_peer_ips` if `peer_ip` is None.
            - Parses the JSON output from "show bgp neighbors <peer_ip> received-routes | json" correctly.
            - Handles multiple paths per prefix.
        """
        routes = []

        peers_to_query = [peer_ip] if peer_ip else [p["ip"] for p in self.find_peer_ips(name)]

        for ip in peers_to_query:
            data = self.read_command_json(name, f"show bgp neighbors {ip} received-routes | json")
            vrf = data.get("vrfs", {}).get("default", {})
            route_entries = vrf.get("bgpRouteEntries", {})

            peer_routes = []
            for prefix, entry in route_entries.items():
                for path in entry.get("bgpRoutePaths", []):
                    route_type = path.get("routeType", {})
                    as_path = path.get("asPathEntry", {}).get("asPath")
                    origin = route_type.get("origin")
                    next_hop = path.get("nextHop")
                    peer_routes.append({
                        "prefix": prefix,
                        "next_hop": next_hop,
                        "active": route_type.get("active", False),
                        "valid": route_type.get("valid", False),
                        "as_path": as_path,
                        "origin": origin,
                    })
            routes.append({"peer": ip, "routes": peer_routes})

        return routes

    def get_asn_info(self, asn: int) -> dict:
        """
        Look up details about a network from PeeringDB using its ASN.
        
        Returns:
            - PeeringDB net_id (needed to query IX connections)
            - Organization name and website
            - Number of IPv4/IPv6 prefixes
            - Peering policy information
            - Other metadata (traffic levels, scope, ratio, etc.)

        Example:
            >>> client.get_asn_info(45528)
            { "id": 3816, "name": "Tikona Digital Networks", "asn": 45528, ... }
        """
        url = f"{self.BASE_URL}/net?asn={asn}"
        resp = requests.get(url)
        resp.raise_for_status()
        data = resp.json().get("data", [])
        if not data:
            return {"error": f"No info found for ASN {asn}"}
        return data[0]

    def get_asn_ix_list(self, net_id: int) -> list:
        """
        Look up all Internet Exchange (IX) connections for a given network ID in PeeringDB.

        Input:
            - net_id: obtained from get_asn_info()

        Returns:
            - IX name
            - IPv4/IPv6 peering addresses
            - Port speed
            - Whether it peers at the route server
            - Operational status

        Example:
            >>> client.get_asn_ix_list(3816)
            [
                { "name": "DE-CIX Mumbai: DE-CIX Mumbai Peering LAN", "ipaddr4": "103.77.110.33", "speed": 100000, ... },
                ...
            ]
        """
        url = f"{self.BASE_URL}/netixlan?net_id={net_id}"
        resp = requests.get(url)
        resp.raise_for_status()
        data = resp.json().get("data", [])
        return data
