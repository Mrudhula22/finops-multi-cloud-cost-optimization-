"""
AWS Cost Explorer adapter — real API with mock fallback.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from cloud.base import CostEntry

logger = logging.getLogger(__name__)
USD_TO_INR = 83.0


class AWSCostAdapter:

    def __init__(self, access_key: Optional[str] = None,
                 secret_key: Optional[str] = None,
                 region: str = "us-east-1"):
        self.region = region
        self._client = None
        self._using_real = False

        if access_key and secret_key and not access_key.startswith("your-"):
            try:
                import boto3
                self._client = boto3.client(
                    "ce",
                    aws_access_key_id=access_key,
                    aws_secret_access_key=secret_key,
                    region_name=region,
                )
                # Validate credentials immediately
                self._client.get_cost_and_usage(
                    TimePeriod={
                        "Start": (datetime.utcnow() - timedelta(days=2)).strftime("%Y-%m-%d"),
                        "End":   (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%d"),
                    },
                    Granularity="DAILY",
                    Metrics=["UnblendedCost"],
                )
                self._using_real = True
                logger.info("✅ AWS Cost Explorer — real credentials connected.")
            except Exception as exc:
                logger.warning("⚠️  AWS credentials invalid or Cost Explorer error: %s", exc)
                self._client = None
        else:
            logger.info("ℹ️  AWS credentials not set — using mock data.")

    @property
    def is_real(self) -> bool:
        return self._using_real

    async def get_cost_summary(self, start_date: datetime, end_date: datetime) -> List[CostEntry]:
        if self._client and self._using_real:
            try:
                return self._fetch_real_costs(start_date, end_date)
            except Exception as exc:
                logger.error("AWS Cost Explorer fetch error: %s", exc)
        return self._mock_cost_summary(start_date, end_date)

    async def get_monthly_total(self, year: int, month: int) -> float:
        start = datetime(year, month, 1)
        end   = datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)
        entries = await self.get_cost_summary(start, end)
        return sum(e.amount for e in entries)

    async def get_historical_costs(self, months: int = 12) -> List[Dict[str, Any]]:
        results = []
        now = datetime.utcnow()
        for i in range(months - 1, -1, -1):
            d = now - timedelta(days=30 * i)
            total = await self.get_monthly_total(d.year, d.month)
            results.append({
                "year": d.year, "month": d.month,
                "date": d.strftime("%Y-%m"),
                "cost": total, "provider": "aws",
            })
        return results

    def _fetch_real_costs(self, start_date: datetime, end_date: datetime) -> List[CostEntry]:
        # Ensure end_date is not today (Cost Explorer requires completed days)
        safe_end = min(end_date, datetime.utcnow() - timedelta(days=1))
        if safe_end <= start_date:
            return []
        response = self._client.get_cost_and_usage(
            TimePeriod={
                "Start": start_date.strftime("%Y-%m-%d"),
                "End":   safe_end.strftime("%Y-%m-%d"),
            },
            Granularity="MONTHLY",
            Metrics=["UnblendedCost"],
            GroupBy=[{"Type": "DIMENSION", "Key": "SERVICE"}],
        )
        entries = []
        for result in response.get("ResultsByTime", []):
            for group in result.get("Groups", []):
                service = group["Keys"][0]
                amount_usd = float(group["Metrics"]["UnblendedCost"]["Amount"])
                if amount_usd > 0:
                    entries.append(CostEntry(
                        provider="aws",
                        service=service,
                        amount=round(amount_usd * USD_TO_INR, 2),
                        period_start=start_date,
                        period_end=end_date,
                    ))
        return entries

    def _mock_cost_summary(self, start_date: datetime, end_date: datetime) -> List[CostEntry]:
        services = {
            "Amazon EC2": 18500, "Amazon RDS": 7200, "Amazon S3": 3800,
            "AWS Lambda": 1200,  "Amazon CloudFront": 1500, "Amazon VPC": 800,
            "AWS Data Transfer": 600, "Amazon Route 53": 300,
        }
        return [
            CostEntry(provider="aws", service=s, amount=a,
                      period_start=start_date, period_end=end_date)
            for s, a in services.items()
        ]
