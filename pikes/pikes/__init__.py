"""Pikes: peer-to-peer calling and texting with no central server.

Every Pikes program is a node. Nodes find each other on the LAN, on a
Tailscale tailnet, by typed-in address, or through a Pikes Room (a small
server anyone can run). Everything between two people is end-to-end
encrypted, so a Room only ever moves sealed bytes around.
"""
__version__ = '1.2'

NODE_PORT = 14115      # Pikes Peak is 14,115 ft
ROOM_PORT = 14116
LAN_PORT = 14117       # UDP discovery beacons
GATEWAY_PORT = 14118   # the phone link (HTTP)
