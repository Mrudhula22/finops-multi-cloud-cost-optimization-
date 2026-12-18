"""
AWS EC2 + CloudWatch compute adapter — real API with mock fallback.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from cloud.base import ResourceInfo

logger = logging.getLogger(__name__)


class AWSComputeAdapter:

    def __init__(self, access_key: Optional[str] = None,
                 secret_key: Optional[str] = None,
                 region: str = "us-east-1"):
        self.region = region
        self._ec2 = None
        self._cw  = None
        self._using_real = False

        if access_key and secret_key and not access_key.startswith("your-"):
            try:
                import boto3
                session = boto3.Session(
                    aws_access_key_id=access_key,
                    aws_secret_access_key=secret_key,
                    region_name=region,
                )
                self._ec2 = session.client("ec2")
                self._cw  = session.client("cloudwatch")
                # Validate
                self._ec2.describe_regions(RegionNames=[region])
                self._using_real = True
                logger.info("✅ AWS EC2 + CloudWatch — real credentials connected.")
            except Exception as exc:
                logger.warning("⚠️  AWS EC2 credentials invalid: %s", exc)
                self._ec2 = None
                self._cw  = None
        else:
            logger.info("ℹ️  AWS EC2 credentials not set — using mock data.")

    @property
    def is_real(self) -> bool:
        return self._using_real

    # ── Instances ─────────────────────────────────────────────────────────────

    async def get_instances(self) -> List[ResourceInfo]:
        if self._ec2 and self._using_real:
            try:
                return self._fetch_real_instances()
            except Exception as exc:
                logger.error("EC2 describe_instances error: %s", exc)
        return self._mock_instances()

    async def get_idle_instances(self, cpu_threshold: float = 5.0) -> List[Dict[str, Any]]:
        """Return instances with avg CPU below threshold over last 7 days."""
        instances = await self.get_instances()
        idle = []
        for inst in instances:
            cpu = inst.configuration.get("avg_cpu_utilization", 0)
            if cpu < cpu_threshold:
                idle.append({
                    "instance_id":   inst.resource_id,
                    "name":          inst.resource_name,
                    "instance_type": inst.configuration.get("instance_type"),
                    "avg_cpu":       cpu,
                    "region":        inst.region,
                    "monthly_cost":  inst.configuration.get("monthly_cost_inr", 0),
                })
        return idle

    async def resize_instance(self, instance_id: str, new_instance_type: str) -> Dict[str, Any]:
        """Stop → modify → start EC2 instance."""
        if not (self._ec2 and self._using_real):
            logger.info("[MOCK] Resizing %s to %s", instance_id, new_instance_type)
            return {"success": True, "instance_id": instance_id, "new_type": new_instance_type, "mode": "mock"}
        try:
            import boto3
            waiter_stop  = self._ec2.get_waiter("instance_stopped")
            waiter_start = self._ec2.get_waiter("instance_running")

            self._ec2.stop_instances(InstanceIds=[instance_id])
            waiter_stop.wait(InstanceIds=[instance_id])

            self._ec2.modify_instance_attribute(
                InstanceId=instance_id,
                Attribute="instanceType",
                Value=new_instance_type,
            )
            self._ec2.start_instances(InstanceIds=[instance_id])
            waiter_start.wait(InstanceIds=[instance_id])

            logger.info("✅ Resized %s to %s", instance_id, new_instance_type)
            return {"success": True, "instance_id": instance_id, "new_type": new_instance_type, "mode": "real"}
        except Exception as exc:
            logger.error("Resize EC2 error: %s", exc)
            return {"success": False, "error": str(exc)}

    async def terminate_instance(self, instance_id: str) -> Dict[str, Any]:
        """Terminate an EC2 instance (after snapshot)."""
        if not (self._ec2 and self._using_real):
            logger.info("[MOCK] Terminating %s", instance_id)
            return {"success": True, "instance_id": instance_id, "mode": "mock"}
        try:
            # Take AMI snapshot before terminating
            snapshot = self._ec2.create_image(
                InstanceId=instance_id,
                Name=f"pre-termination-backup-{instance_id}-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}",
                NoReboot=True,
            )
            ami_id = snapshot.get("ImageId")
            self._ec2.terminate_instances(InstanceIds=[instance_id])
            logger.info("✅ Terminated %s (backup AMI: %s)", instance_id, ami_id)
            return {"success": True, "instance_id": instance_id, "backup_ami": ami_id, "mode": "real"}
        except Exception as exc:
            logger.error("Terminate EC2 error: %s", exc)
            return {"success": False, "error": str(exc)}

    async def get_instance_pricing(self, instance_type: str, region: str = "us-east-1") -> float:
        pricing_usd = {
            "t3.micro": 7.59,   "t3.small": 15.18,  "t3.medium": 30.37,
            "t3.large": 60.74,  "t3.xlarge": 121.47, "t3.2xlarge": 242.94,
            "m5.large": 69.12,  "m5.xlarge": 138.24, "m5.2xlarge": 276.48,
            "m5.4xlarge": 552.96, "c5.large": 61.20, "c5.xlarge": 122.40,
            "r5.large": 90.72,  "r5.xlarge": 181.44,
        }
        return round(pricing_usd.get(instance_type, 50.0) * 83.0, 2)

    # ── CloudWatch CPU ────────────────────────────────────────────────────────

    def _get_avg_cpu(self, instance_id: str, days: int = 7) -> float:
        """Fetch average CPU from CloudWatch for the last N days."""
        if not (self._cw and self._using_real):
            return 0.0
        try:
            end   = datetime.utcnow()
            start = end - timedelta(days=days)
            response = self._cw.get_metric_statistics(
                Namespace="AWS/EC2",
                MetricName="CPUUtilization",
                Dimensions=[{"Name": "InstanceId", "Value": instance_id}],
                StartTime=start,
                EndTime=end,
                Period=86400,  # 1 day granularity
                Statistics=["Average"],
            )
            datapoints = response.get("Datapoints", [])
            if datapoints:
                return round(sum(d["Average"] for d in datapoints) / len(datapoints), 2)
        except Exception as exc:
            logger.warning("CloudWatch CPU fetch error for %s: %s", instance_id, exc)
        return 0.0

    def _get_monthly_cost_for_instance(self, instance_type: str) -> float:
        """Estimate monthly cost in INR based on instance type."""
        pricing_usd = {
            "t3.micro": 7.59,   "t3.small": 15.18,  "t3.medium": 30.37,
            "t3.large": 60.74,  "t3.xlarge": 121.47, "t3.2xlarge": 242.94,
            "m5.large": 69.12,  "m5.xlarge": 138.24, "m5.2xlarge": 276.48,
            "c5.large": 61.20,  "c5.xlarge": 122.40,
            "r5.large": 90.72,  "r5.xlarge": 181.44,
        }
        return round(pricing_usd.get(instance_type, 50.0) * 83.0, 2)

    # ── Internal ──────────────────────────────────────────────────────────────

    def _fetch_real_instances(self) -> List[ResourceInfo]:
        response = self._ec2.describe_instances(
            Filters=[{"Name": "instance-state-name", "Values": ["running"]}]
        )
        instances = []
        for reservation in response.get("Reservations", []):
            for inst in reservation.get("Instances", []):
                instance_id   = inst["InstanceId"]
                instance_type = inst["InstanceType"]
                name = next(
                    (t["Value"] for t in inst.get("Tags", []) if t["Key"] == "Name"),
                    instance_id,
                )
                # Fetch real CPU from CloudWatch
                avg_cpu = self._get_avg_cpu(instance_id, days=7)
                monthly_cost = self._get_monthly_cost_for_instance(instance_type)

                instances.append(ResourceInfo(
                    resource_id=instance_id,
                    resource_name=name,
                    resource_type="compute",
                    provider="aws",
                    region=inst.get("Placement", {}).get("AvailabilityZone", self.region),
                    configuration={
                        "instance_type":       instance_type,
                        "state":               inst["State"]["Name"],
                        "launch_time":         str(inst.get("LaunchTime", "")),
                        "avg_cpu_utilization": avg_cpu,
                        "monthly_cost_inr":    monthly_cost,
                        "platform":            inst.get("Platform", "linux"),
                        "vpc_id":              inst.get("VpcId", ""),
                    },
                    tags={t["Key"]: t["Value"] for t in inst.get("Tags", [])},
                ))
        logger.info("✅ Fetched %d real EC2 instances", len(instances))
        return instances

    def _mock_instances(self) -> List[ResourceInfo]:
        mock_data = [
            ("i-0abc123456789001", "web-server-prod",  "t3.large",   "us-east-1a", 28.4, 5040),
            ("i-0abc123456789002", "api-server-prod",  "m5.xlarge",  "us-east-1b", 35.2, 11476),
            ("i-0abc123456789003", "db-server-prod",   "r5.large",   "us-east-1a", 62.1, 7530),
            ("i-0abc123456789004", "worker-dev",       "t3.medium",  "us-east-1c",  3.1, 2521),
            ("i-0abc123456789005", "batch-processor",  "c5.xlarge",  "us-east-1b",  4.8, 10159),
        ]
        return [
            ResourceInfo(
                resource_id=iid, resource_name=name,
                resource_type="compute", provider="aws", region=zone,
                configuration={
                    "instance_type": itype,
                    "avg_cpu_utilization": cpu,
                    "monthly_cost_inr": cost,
                },
            )
            for iid, name, itype, zone, cpu, cost in mock_data
        ]
