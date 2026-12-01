"""
整合 Plugin 抽象基底類別
所有平台整合（Discord / LINE / Meet）都實作此 ABC
"""

from abc import ABC, abstractmethod


class IntegrationPlugin(ABC):
    """平台整合插件介面"""

    @property
    @abstractmethod
    def name(self) -> str:
        """插件名稱"""

    @property
    @abstractmethod
    def connected(self) -> bool:
        """是否已連線"""

    @abstractmethod
    async def start(self):
        """啟動整合"""

    @abstractmethod
    async def stop(self):
        """停止整合"""

    def status(self) -> dict:
        return {
            "name": self.name,
            "connected": self.connected,
        }
