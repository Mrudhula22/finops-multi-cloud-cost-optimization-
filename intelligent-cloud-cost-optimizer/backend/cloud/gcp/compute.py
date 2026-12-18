"""
GCP Compute Engine adapter — real API with mock fallback.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from cloud.base import ResourceInfo

logger = logging.getLogger(__name__)


class GCPComputeAdapter:

    def __init__(self, project_id: Optional[str] = None,
                 credentials_file: Optional[str] = None,
                 region: str = "us-central1"):
        self.project_id  = project_id
        self.region      = region
        self._client     = None
        self._mon_client = None
        self._using_real = False

        if project_id and not str(project_id).startswith("your-"):
            try:
                from google.cloud import compute_v1, monitoring_v3
                if credentials_file:
                    import google.oauth2.service_account as sa
                    creds = sa.Credentials.from_service_account_file(credentials_file)
                    self._client     = compute_v1.InstancesClient(credentials=creds)
                    self._mon_client = monitoring_v3.MetricServiceClient(credentials=creds)
                else:
                    self._client     = compute_v1.InstancesClient()
                    self._mon_client = monitoring_v3.MetricServiceClient()
                # Validate
                next(iter(self._client.aggregated_list(project=project_id)), None)
                self._using_real = True
                logger.info("✅ GCP Compute — real credentials connected.")
            except Exception as exc:
                logger.warning("⚠️  GCP Compute credentials invalid: %s", exc)
                self._client     = None
                self._mon_client = None
        else:
            logger.info("ℹ️  GCP credentials not set — using mock data.")

    @property
    def is_real(self) -> bool:
        return self._using_real

    async def get_instances(self) -> List[ResourceInfo]:
        if self._client and self._using_real:
            try:
                return self._fetch_real_instances()
            except Exception as exc:
                logger.error("GCP instance list error: %s", exc)
        return self._mock_instances()

    async def get_idle_instances(self, cpu_threshold: float = 5.0) -> List[Dict]:
        instances = await self.get_instances()
        return [
            {
                "instance_name": inst.resource_name,
                "machine_type":  inst.configuration.get("machine_type"),
                "avg_cpu":       inst.configuration.get("avg_cpu_utilization", 0),
                "zone":          inst.region,
                "monthly_cost":  inst.configuration.get("monthly_cost_inr", 0),
                "resource_id":   inst.resource_id,
            }
            for inst in instances
            if inst.configuration.get("avg_cpu_utilization", 0) < cpu_threshold
        ]

    async def get_instance_pricing(self, machine_type: str) -> float:
        pricing_usd = {
            "e2-micro": 6.11,       "e2-small": 12.23,     "e2-medium": 24.46,
            "e2-standard-2": 48.91, "e2-standard-4": 97.83,
            "n1-standard-1": 34.67, "n1-standard-2": 69.35, "n1-standard-4": 138.70,
            "n2-standard-2": 78.11, "n2-standard-4": 156.22,
            "n1-highmem-2":  91.25, "n1-highmem-4":  182.50,
            "c2-standard-4": 165.10,
        }
        return round(pricing_usd.get(machine_type, 40.0) * 83.0, 2)

    def _get_avg_cpu(self, instance_name: str, zone: str, days: int = 7) -> float:
        """Fetch average CPU from Cloud Monitoring."""
        if not (self._mon_client and self._using_real):
            return 0.0
        try:
            from google.cloud import monitoring_v3
            from google.protobuf import timestamp_pb2

            end_time   = datetime.utcnow()
            start_time = end_time - timedelta(days=days)

            interval = monitoring_v3.TimeInterval(
                end_time={"seconds": int(end_time.timestamp())},
                start_time={"seconds": int(start_time.timestamp())},
            )
            request = monitoring_v3.ListTimeSeriesRequest(
                name=f"projects/{self.project_id}",
                filter=f'metric.type="compute.googleapis.com/instance/cpu/utilization" AND resource.labels.instance_name="{instance_name}"',
                interval=interval,
                view=monitoring_v3.ListTimeSeriesRequest.TimeSeriesView.FULL,
            )
            results = self._mon_client.list_time_series(request=request)
            values  = []
            for ts in results:
                for point in ts.points:
                    values.append(point.value.double_value * 100)  # convert to %
            return round(sum(values) / len(values), 2) if values else 0.0
        except Exception as exc:
            logger.warning("GCP Monitoring CPU error for %s: %s", instance_name, exc)
            return 0.0

    def _fetch_real_instances(self) -> List[ResourceInfo]:
        agg = self._client.aggregated_list(project=self.project_id)
        instances = []
        for zone_path, response in agg:
            for inst in (response.instances or []):
                if inst.status != "RUNNING":
                    continue
                machine_type = inst.machine_type.split("/")[-1]
                zone_name    = zone_path.replace("zones/", "").split("/")[-1]
                avg_cpu      = self._get_avg_cpu(inst.name, zone_name)
                monthly_cost = 0
                # get pricing
                import asyncio
                try:
                    monthly_cost = asyncio.get_event_loop().run_until_complete(
                        self.get_instance_pricing(machine_type)
                    )
                except Exception:
                    pricing_usd = {"e2-medium": 24.46, "n1-standard-2": 69.35}
                    monthly_cost = round(pricing_usd.get(machine_type, 40.0) * 83.0, 2)

                instances.append(ResourceInfo(
                    resource_id=str(inst.id),
                    resource_name=inst.name,
                    resource_type="compute",
                    provider="gcp",
                    region=zone_name,
                    configuration={
                        "machine_type":        machine_type,
                        "avg_cpu_utilization": avg_cpu,
                        "monthly_cost_inr":    monthly_cost,
                        "status":              inst.status,
                    },
                    tags=dict(inst.labels or {}),
                ))
        logger.info("✅ Fetched %d real GCP instances", len(instances))
        return instances

    def _mock_instances(self) -> List[ResourceInfo]:
        data = [
            ("instance-web-prod", "n1-standard-2",  "us-central1-a", 25.3,  5756),
            ("instance-api-prod", "n2-standard-4",  "us-central1-b", 32.1, 12965),
            ("instance-db-prod",  "n1-standard-4",  "us-central1-a", 58.0, 11514),
            ("instance-dev",      "e2-medium",       "us-central1-c",  3.8,  2030),
        ]
        return [
            ResourceInfo(
                resource_id=f"gcp-{name}",
                resource_name=name,
                resource_type="compute",
                provider="gcp",
                region=region,
                configuration={
                    "machine_type":        mt,
                    "avg_cpu_utilization": cpu,
                    "monthly_cost_inr":    cost,
                },
            )
            for name, mt, region, cpu, cost in data
        ]
