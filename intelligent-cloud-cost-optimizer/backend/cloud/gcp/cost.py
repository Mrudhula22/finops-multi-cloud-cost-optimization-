"""
GCP Cloud Billing adapter — BigQuery billing export with mock fallback.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from cloud.base import CostEntry

logger = logging.getLogger(__name__)
USD_TO_INR = 83.0


class GCPCostAdapter:

    def __init__(self, project_id: Optional[str] = None,
                 credentials_file: Optional[str] = None,
                 region: str = "us-central1"):
        self.project_id      = project_id
        self.region          = region
        self._bq_client      = None
        self._billing_dataset = None   # set via env: GCP_BILLING_DATASET e.g. "my_dataset.gcp_billing_export"
        self._using_real     = False

        if project_id and not str(project_id).startswith("your-"):
            try:
                from google.cloud import bigquery
                if credentials_file:
                    import google.oauth2.service_account as sa
                    creds = sa.Credentials.from_service_account_file(credentials_file)
                    self._bq_client = bigquery.Client(project=project_id, credentials=creds)
                else:
                    self._bq_client = bigquery.Client(project=project_id)

                # Try to detect billing export dataset
                import os
                self._billing_dataset = os.getenv("GCP_BILLING_DATASET", "")
                if self._billing_dataset:
                    # Validate with a test query
                    test_query = f"SELECT COUNT(*) FROM `{self._billing_dataset}` LIMIT 1"
                    self._bq_client.query(test_query).result()
                    self._using_real = True
                    logger.info("✅ GCP BigQuery billing export — real data connected.")
                else:
                    logger.info("ℹ️  GCP_BILLING_DATASET not set — using mock data. Set env var to enable real billing.")
            except Exception as exc:
                logger.warning("⚠️  GCP BigQuery unavailable: %s", exc)
                self._bq_client = None
        else:
            logger.info("ℹ️  GCP credentials not set — using mock data.")

    @property
    def is_real(self) -> bool:
        return self._using_real

    async def get_cost_summary(self, start_date: datetime, end_date: datetime) -> List[CostEntry]:
        if self._bq_client and self._using_real and self._billing_dataset:
            try:
                return self._fetch_real_costs(start_date, end_date)
            except Exception as exc:
                logger.error("GCP billing fetch error: %s", exc)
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
                "cost": total, "provider": "gcp",
            })
        return results

    def _fetch_real_costs(self, start_date: datetime, end_date: datetime) -> List[CostEntry]:
        """Query GCP billing export from BigQuery."""
        query = f"""
            SELECT
                service.description AS service,
                SUM(cost) AS total_cost_usd
            FROM `{self._billing_dataset}`
            WHERE
                DATE(_PARTITIONTIME) BETWEEN '{start_date.strftime("%Y-%m-%d")}' AND '{end_date.strftime("%Y-%m-%d")}'
                AND project.id = '{self.project_id}'
            GROUP BY service
            ORDER BY total_cost_usd DESC
        """
        rows = self._bq_client.query(query).result()
        entries = []
        for row in rows:
            if row.total_cost_usd > 0:
                entries.append(CostEntry(
                    provider="gcp",
                    service=row.service,
                    amount=round(float(row.total_cost_usd) * USD_TO_INR, 2),
                    period_start=start_date,
                    period_end=end_date,
                ))
        logger.info("✅ Fetched %d GCP cost entries from BigQuery", len(entries))
        return entries

    def _mock_cost_summary(self, start_date: datetime, end_date: datetime) -> List[CostEntry]:
        services = {
            "Compute Engine": 12000, "Cloud SQL": 4500,
            "Cloud Storage": 2200,   "Google Kubernetes Engine": 5800,
            "BigQuery": 2100,        "Cloud Run": 1800,
            "Cloud CDN": 900,        "Networking": 700,
        }
        return [
            CostEntry(provider="gcp", service=s, amount=a,
                      period_start=start_date, period_end=end_date)
            for s, a in services.items()
        ]
