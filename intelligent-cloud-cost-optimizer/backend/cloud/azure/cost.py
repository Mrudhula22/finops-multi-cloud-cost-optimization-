"""
Azure Cost Management adapter — real API with mock fallback.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from cloud.base import CostEntry

logger = logging.getLogger(__name__)
USD_TO_INR = 83.0


class AzureCostAdapter:

    def __init__(self, subscription_id: Optional[str] = None,
                 tenant_id: Optional[str] = None,
                 client_id: Optional[str] = None,
                 client_secret: Optional[str] = None):
        self.subscription_id = subscription_id
        self._client = None
        self._using_real = False

        if all([subscription_id, tenant_id, client_id, client_secret]) and \
           not str(subscription_id).startswith("your-"):
            try:
                from azure.identity import ClientSecretCredential
                from azure.mgmt.costmanagement import CostManagementClient
                cred = ClientSecretCredential(tenant_id, client_id, client_secret)
                self._client = CostManagementClient(cred)
                # Validate by doing a quick test query
                self._test_connection()
                self._using_real = True
                logger.info("✅ Azure Cost Management — real credentials connected.")
            except Exception as exc:
                logger.warning("⚠️  Azure credentials invalid: %s", exc)
                self._client = None
        else:
            logger.info("ℹ️  Azure credentials not set — using mock data.")

    @property
    def is_real(self) -> bool:
        return self._using_real

    def _test_connection(self):
        """Quick validation ping."""
        scope = f"/subscriptions/{self.subscription_id}"
        end   = datetime.utcnow() - timedelta(days=1)
        start = end - timedelta(days=2)
        from azure.mgmt.costmanagement.models import (
            QueryDefinition, QueryTimePeriod, QueryDataset
        )
        query = QueryDefinition(
            type="Usage",
            timeframe="Custom",
            time_period=QueryTimePeriod(from_property=start, to=end),
            dataset=QueryDataset(granularity="Daily"),
        )
        self._client.query.usage(scope, query)

    async def get_cost_summary(self, start_date: datetime, end_date: datetime) -> List[CostEntry]:
        if self._client and self._using_real:
            try:
                return self._fetch_real_costs(start_date, end_date)
            except Exception as exc:
                logger.error("Azure cost fetch error: %s", exc)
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
                "cost": total, "provider": "azure",
            })
        return results

    def _fetch_real_costs(self, start_date: datetime, end_date: datetime) -> List[CostEntry]:
        safe_end = min(end_date, datetime.utcnow() - timedelta(days=1))
        if safe_end <= start_date:
            return []
        scope = f"/subscriptions/{self.subscription_id}"
        from azure.mgmt.costmanagement.models import (
            QueryDefinition, QueryTimePeriod, QueryDataset, QueryGrouping
        )
        query = QueryDefinition(
            type="Usage",
            timeframe="Custom",
            time_period=QueryTimePeriod(from_property=start_date, to=safe_end),
            dataset=QueryDataset(
                granularity="Monthly",
                grouping=[QueryGrouping(type="Dimension", name="ServiceName")],
            ),
        )
        result = self._client.query.usage(scope, query)
        entries = []
        for row in result.rows:
            amount_usd = float(row[0])
            service    = str(row[1]) if len(row) > 1 else "Unknown"
            if amount_usd > 0:
                entries.append(CostEntry(
                    provider="azure",
                    service=service,
                    amount=round(amount_usd * USD_TO_INR, 2),
                    period_start=start_date,
                    period_end=end_date,
                ))
        logger.info("✅ Fetched %d Azure cost entries", len(entries))
        return entries

    def _mock_cost_summary(self, start_date: datetime, end_date: datetime) -> List[CostEntry]:
        services = {
            "Virtual Machines": 14200, "Azure SQL Database": 5800,
            "Azure Blob Storage": 2900, "Azure App Service": 3200,
            "Azure Kubernetes Service": 6100, "Azure Monitor": 800,
            "Azure Networking": 1500, "Azure Active Directory": 500,
        }
        return [
            CostEntry(provider="azure", service=s, amount=a,
                      period_start=start_date, period_end=end_date)
            for s, a in services.items()
        ]
