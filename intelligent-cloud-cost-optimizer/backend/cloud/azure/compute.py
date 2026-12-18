"""
Azure Virtual Machine compute adapter — real API with mock fallback.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from cloud.base import ResourceInfo

logger = logging.getLogger(__name__)


class AzureComputeAdapter:

    def __init__(self, subscription_id: Optional[str] = None,
                 tenant_id: Optional[str] = None,
                 client_id: Optional[str] = None,
                 client_secret: Optional[str] = None):
        self.subscription_id = subscription_id
        self._compute_client  = None
        self._monitor_client  = None
        self._using_real      = False

        if all([subscription_id, tenant_id, client_id, client_secret]) and \
           not str(subscription_id).startswith("your-"):
            try:
                from azure.identity import ClientSecretCredential
                from azure.mgmt.compute import ComputeManagementClient
                from azure.mgmt.monitor import MonitorManagementClient
                cred = ClientSecretCredential(tenant_id, client_id, client_secret)
                self._compute_client = ComputeManagementClient(cred, subscription_id)
                self._monitor_client = MonitorManagementClient(cred, subscription_id)
                # Validate
                list(self._compute_client.virtual_machines.list_all())
                self._using_real = True
                logger.info("✅ Azure Compute — real credentials connected.")
            except Exception as exc:
                logger.warning("⚠️  Azure Compute credentials invalid: %s", exc)
                self._compute_client = None
                self._monitor_client = None
        else:
            logger.info("ℹ️  Azure credentials not set — using mock data.")

    @property
    def is_real(self) -> bool:
        return self._using_real

    async def get_instances(self) -> List[ResourceInfo]:
        if self._compute_client and self._using_real:
            try:
                return self._fetch_real_instances()
            except Exception as exc:
                logger.error("Azure VM list error: %s", exc)
        return self._mock_instances()

    async def get_idle_instances(self, cpu_threshold: float = 5.0) -> List[Dict]:
        instances = await self.get_instances()
        return [
            {
                "vm_name":    inst.resource_name,
                "vm_size":    inst.configuration.get("vm_size"),
                "avg_cpu":    inst.configuration.get("avg_cpu_utilization", 0),
                "region":     inst.region,
                "monthly_cost": inst.configuration.get("monthly_cost_inr", 0),
                "resource_id": inst.resource_id,
            }
            for inst in instances
            if inst.configuration.get("avg_cpu_utilization", 0) < cpu_threshold
        ]

    async def resize_vm(self, resource_group: str, vm_name: str, new_size: str) -> Dict[str, Any]:
        if not (self._compute_client and self._using_real):
            logger.info("[MOCK] Resize Azure VM %s to %s", vm_name, new_size)
            return {"success": True, "vm_name": vm_name, "new_size": new_size, "mode": "mock"}
        try:
            from azure.mgmt.compute.models import VirtualMachineUpdate, HardwareProfile
            update = VirtualMachineUpdate(
                hardware_profile=HardwareProfile(vm_size=new_size)
            )
            poller = self._compute_client.virtual_machines.begin_update(
                resource_group, vm_name, update
            )
            poller.result()
            logger.info("✅ Resized Azure VM %s to %s", vm_name, new_size)
            return {"success": True, "vm_name": vm_name, "new_size": new_size, "mode": "real"}
        except Exception as exc:
            logger.error("Azure resize error: %s", exc)
            return {"success": False, "error": str(exc)}

    async def deallocate_vm(self, resource_group: str, vm_name: str) -> Dict[str, Any]:
        """Deallocate (stop + deallocate billing) an Azure VM."""
        if not (self._compute_client and self._using_real):
            logger.info("[MOCK] Deallocating Azure VM %s", vm_name)
            return {"success": True, "vm_name": vm_name, "mode": "mock"}
        try:
            poller = self._compute_client.virtual_machines.begin_deallocate(
                resource_group, vm_name
            )
            poller.result()
            logger.info("✅ Deallocated Azure VM %s", vm_name)
            return {"success": True, "vm_name": vm_name, "mode": "real"}
        except Exception as exc:
            logger.error("Azure deallocate error: %s", exc)
            return {"success": False, "error": str(exc)}

    def _get_avg_cpu(self, resource_id: str, days: int = 7) -> float:
        """Fetch average CPU from Azure Monitor."""
        if not (self._monitor_client and self._using_real):
            return 0.0
        try:
            end   = datetime.utcnow()
            start = end - timedelta(days=days)
            metrics = self._monitor_client.metrics.list(
                resource_id,
                timespan=f"{start.isoformat()}/{end.isoformat()}",
                interval="P1D",
                metricnames="Percentage CPU",
                aggregation="Average",
            )
            values = []
            for item in metrics.value:
                for ts in item.timeseries:
                    for dp in ts.data:
                        if dp.average is not None:
                            values.append(dp.average)
            return round(sum(values) / len(values), 2) if values else 0.0
        except Exception as exc:
            logger.warning("Azure Monitor CPU error: %s", exc)
            return 0.0

    def _get_vm_pricing(self, vm_size: str) -> float:
        pricing_usd = {
            "Standard_B1s": 7.59,    "Standard_B2s": 30.37,   "Standard_B4ms": 121.47,
            "Standard_D2s_v3": 69.12, "Standard_D4s_v3": 138.24,
            "Standard_E2s_v3": 90.72, "Standard_F2s_v2": 61.20,
        }
        return round(pricing_usd.get(vm_size, 50.0) * 83.0, 2)

    def _fetch_real_instances(self) -> List[ResourceInfo]:
        vms = list(self._compute_client.virtual_machines.list_all())
        instances = []
        for vm in vms:
            vm_size = vm.hardware_profile.vm_size if vm.hardware_profile else "Unknown"
            avg_cpu = self._get_avg_cpu(vm.id, days=7)
            monthly_cost = self._get_vm_pricing(vm_size)
            # Extract resource group from VM id
            parts = vm.id.split("/")
            rg_idx = parts.index("resourceGroups") + 1 if "resourceGroups" in parts else -1
            resource_group = parts[rg_idx] if rg_idx > 0 else "unknown-rg"

            instances.append(ResourceInfo(
                resource_id=vm.id,
                resource_name=vm.name,
                resource_type="compute",
                provider="azure",
                region=vm.location,
                configuration={
                    "vm_size":             vm_size,
                    "avg_cpu_utilization": avg_cpu,
                    "monthly_cost_inr":    monthly_cost,
                    "resource_group":      resource_group,
                },
                tags=dict(vm.tags or {}),
            ))
        logger.info("✅ Fetched %d real Azure VMs", len(instances))
        return instances

    def _mock_instances(self) -> List[ResourceInfo]:
        data = [
            ("vm-web-prod",   "Standard_D2s_v3", "eastus",  29.1, 5736),
            ("vm-api-prod",   "Standard_D4s_v3", "eastus",  38.5, 11472),
            ("vm-db-prod",    "Standard_E2s_v3", "eastus",  55.0, 7530),
            ("vm-dev-worker", "Standard_B2s",    "eastus2",  4.2, 2521),
        ]
        return [
            ResourceInfo(
                resource_id=f"/subscriptions/mock/resourceGroups/rg-prod/providers/Microsoft.Compute/virtualMachines/{name}",
                resource_name=name,
                resource_type="compute",
                provider="azure",
                region=region,
                configuration={
                    "vm_size": size,
                    "avg_cpu_utilization": cpu,
                    "monthly_cost_inr": cost,
                    "resource_group": "rg-prod",
                },
            )
            for name, size, region, cpu, cost in data
        ]
