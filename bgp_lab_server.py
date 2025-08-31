#!/usr/bin/env python3
"""
MCP Server for Lab Networking (Full Version)
Exposes LabClient methods for BGP, interfaces, reachability, and configuration,
including all safe methods except raw CLI reads.
"""
import json
import asyncio
from pathlib import Path
from mcp.server import Server, NotificationOptions
from mcp.server.models import InitializationOptions
from mcp.server.stdio import stdio_server
import mcp.types as types
from mcp import types
from lab_client import LabClient

# Initialize LabClient and MCP Server
lc = LabClient(devices_file=str(Path(__file__).parent / "devices.json"))
server = Server("lab-network-expanded")

# -----------------------------
# RESOURCES
# -----------------------------
@server.list_resources()
async def list_resources() -> list[types.Resource]:
    return [
        types.Resource(uri="bgp://peers", name="BGP Neighbors",
                       description="All BGP neighbors for lab devices", mimeType="application/json"),
        types.Resource(uri="interfaces://status", name="Interface Status",
                       description="Operational status of all interfaces on a device", mimeType="application/json"),
        types.Resource(uri="routes://received", name="Received Routes",
                       description="BGP routes received from a peer", mimeType="application/json"),
        types.Resource(uri="ping://stats", name="Ping Stats",
                       description="Reachability information and RTT statistics", mimeType="application/json"),
        types.Resource(uri="ix_ready://check", name="Interface l3 Readiness",
                       description="Check if interface is ready for peering", mimeType="application/json"),
        types.Resource(uri="rtt://stats", name="RTT Stats",
                       description="Round-trip time statistics for a target IP", mimeType="application/json"),
    ]


@server.read_resource()
async def read_resource(uri: str, arguments: dict = None):
    arguments = arguments or {}
    device = arguments.get("device")
    peer_ip = arguments.get("peer_ip")
    intf = arguments.get("interface")
    target_ip = arguments.get("target_ip")
    prefix = arguments.get("prefix")

    if uri == "bgp://peers":
        return lc.find_peer_ips(device)
    elif uri == "interfaces://status":
        return lc.check_interfaces_up(device)
    elif uri == "routes://received":
        return lc.get_received_routes(device, peer_ip)
    elif uri == "ping://stats":
        reachable, stats = lc.is_ip_reachable(device, target_ip)
        return {"reachable": reachable, "stats": stats}
    elif uri == "ix_ready://check":
        ready, msg = lc.check_ix_interface_ready(device, intf)
        return {"ready": ready, "msg": msg}
    elif uri == "rtt://stats":
        return lc.get_rtt(device, target_ip)
    else:
        raise ValueError(f"Unknown resource: {uri}")


# -----------------------------
# TOOLS
# -----------------------------
@server.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        types.Tool(name="configure_bgp_neighbor", description="Configure a BGP neighbor on a lab device",
                   inputSchema={
                       "type": "object",
                       "properties": {
                           "device": {"type": "string"},
                           "neighbor_ip": {"type": "string"},
                           "remote_as": {"type": "number"},
                           "activate_af": {"type": "boolean"},
                           "networks": {"type": "array", "items": {"type": "string"}}
                       },
                       "required": ["device", "neighbor_ip", "remote_as"]
                   }),
        types.Tool(name="get_bgp_paths", description="Return BGP paths for a prefix",
                   inputSchema={
                       "type": "object",
                       "properties": {
                           "device": {"type": "string"},
                           "prefix": {"type": "string"}
                       },
                       "required": ["device", "prefix"]
                   }),
        types.Tool(name="ping_ip", description="Ping a target IP from a device",
                   inputSchema={
                       "type": "object",
                       "properties": {
                           "device": {"type": "string"},
                           "target_ip": {"type": "string"},
                           "count": {"type": "number"},
                           "source_interface": {"type": "string"}
                       },
                       "required": ["device", "target_ip"]
                   }),
        types.Tool(name="check_if_interface_ready", description="Check if interface is ready for l3 config",
                   inputSchema={
                       "type": "object",
                       "properties": {
                           "device": {"type": "string"},
                           "interface": {"type": "string"}
                       },
                       "required": ["device", "interface"]
                   }),
        types.Tool(name="get_received_routes", description="Return received BGP routes from a peer",
                   inputSchema={
                       "type": "object",
                       "properties": {
                           "device": {"type": "string"},
                           "peer_ip": {"type": "string"}
                       },
                       "required": ["device", "peer_ip"]
                   }),
        types.Tool(name="get_rtt", description="Get RTT statistics to a target IP",
                   inputSchema={
                       "type": "object",
                       "properties": {
                           "device": {"type": "string"},
                           "target_ip": {"type": "string"},
                           "count": {"type": "number"},
                           "source_interface": {"type": "string"}
                       },
                       "required": ["device", "target_ip"]
                   }),
        types.Tool(name="check_interfaces_up", description="Return interface operational status",
                   inputSchema={
                       "type": "object",
                       "properties": {
                           "device": {"type": "string"}
                       },
                       "required": ["device"]
                   }),
        types.Tool(
                    name="get_asn_info",
                    description="Look up details about a network from PeeringDB using its ASN. "
                                "Returns net_id (needed to fetch IX info), organization name, "
                                "prefix counts, peering policy, and other metadata.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "asn": {"type": "integer", "description": "The Autonomous System Number (ASN) to look up."}
                        },
                        "required": ["asn"]
                    }
                ),

        types.Tool(
                    name="get_asn_ix_list",
                    description="Look up all Internet Exchange (IX) connections for a given PeeringDB net_id. "
                                "Call get_asn_info first to get the net_id, then use this to retrieve IX names, "
                                "peering IPs, port speeds, and status.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "net_id": {"type": "integer", "description": "The PeeringDB net_id returned from get_asn_info."}
                        },
                        "required": ["net_id"]
                    }
                )
            ]

@server.call_tool()
async def call_tool(name: str, arguments: dict):
    if name == "configure_bgp_neighbor":
        result = lc.configure_bgp_neighbor(
            name=arguments["device"],
            neighbor_ip=arguments["neighbor_ip"],
            remote_as=arguments["remote_as"],
            activate_af=arguments.get("activate_af", True),
            networks=arguments.get("networks")
        )
    elif name == "get_bgp_paths":
        prefix = arguments["prefix"]
        result = lc.get_bgp_paths(
            name=arguments["device"],
            prefix=prefix
        )
        if not result and prefix.endswith("/32"):
            prefix_no_mask = prefix.split("/")[0]
            result = lc.get_bgp_paths(
                name=arguments["device"],
                prefix=prefix_no_mask
            )
    elif name == "ping_ip":
        reachable, stats = lc.is_ip_reachable(
            name=arguments["device"],
            target_ip=arguments["target_ip"],
            count=arguments.get("count", 5),
            source_interface=arguments.get("source_interface")
        )
        result = {"reachable": reachable, "stats": stats}
    elif name == "check_if_interface_ready":
        ready, msg = lc.check_ix_interface_ready(
            arguments["device"],
            arguments["interface"]
        )
        result = {"ready": ready, "msg": msg}
    elif name == "get_received_routes":
        result = lc.get_received_routes(
            arguments["device"], 
            arguments["peer_ip"]
        )
    elif name == "get_rtt":
        result = lc.get_rtt(arguments["device"], arguments["target_ip"])
    elif name == "check_interfaces_up":
        result = lc.check_interfaces_up(arguments["device"])
    elif name == "get_asn_info":
        result = lc.get_asn_info(arguments["asn"])
    elif name == "get_asn_ix_list":
        result = lc.get_asn_ix_list(arguments["net_id"])
    else:
        raise ValueError(f"Unknown tool: {name}")

    # ✅ Wrap everything in TextContent for MCP validation
    return [types.TextContent(type="text", text=json.dumps(result, indent=2))]



# -----------------------------
# MAIN
# -----------------------------
async def main():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name="lab-network-expanded",
                server_version="0.2.0",
                capabilities=server.get_capabilities(
                    notification_options=NotificationOptions(),
                    experimental_capabilities={}
                )
            ),
        )


if __name__ == "__main__":
    asyncio.run(main())
