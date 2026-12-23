"""Controller <-> hidden-desktop worker IPC.

Two one-way Windows named pipes (c2w / w2c) carry length-prefixed JSON and
binary frames; RpcClient correlates request ids with timeouts/cancellation.
"""

__all__: list[str] = []
