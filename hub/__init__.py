"""数据流转中心进程包（module_id = ``hub``，不参与业务留痕）。"""

from hub.server import HubServer

__all__ = ["HubServer"]
