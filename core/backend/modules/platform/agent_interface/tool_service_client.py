"""线上后台工具服务的客户端小段（调用方经 SSH 交给线上机系统自带的 python3 跑，不导入后端）。"""

from __future__ import annotations

# 值班台那头用系统自带的 python3 跑这段（不导入后端，几 MB）：连上套接字、发一行（请求放在第二个参数里）、收一行。
# 套接字不在（后台正在重启）时退出码 3，调用方照实报“工具服务没在跑”。
CLIENT_SOURCE = r"""
import socket, sys
path, request = sys.argv[1], sys.argv[2].encode()
client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
client.settimeout(900)
try:
    client.connect(path)
except (FileNotFoundError, ConnectionRefusedError):
    sys.exit(3)
client.sendall(request.rstrip(b"\n") + b"\n")
chunks = []
while True:
    chunk = client.recv(65536)
    if not chunk:
        break
    chunks.append(chunk)
sys.stdout.buffer.write(b"".join(chunks))
"""



__all__ = ["CLIENT_SOURCE"]
