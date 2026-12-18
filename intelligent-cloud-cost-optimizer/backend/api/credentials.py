"""
Credential Validation API.
Lets users test their AWS / Azure / GCP keys before using the system.
"""

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter
from pydantic import BaseModel

logger = logging.getLogger(__name__)

router = APIRouter()


# ── Request models ────────────────────────────────────────────────────────────

class AWSCredentials(BaseModel):
    aws_access_key_id:     str
    aws_secret_access_key: str
    aws_region:            str = "us-east-1"
    aws_account_id:        Optional[str] = None


class AzureCredentials(BaseModel):
    subscription_id: str
    tenant_id:       str
    client_id:       str
    client_secret:   str


class GCPCredentials(BaseModel):
    project_id:       str
    credentials_file: Optional[str] = None   # path to service-account JSON
    billing_dataset:  Optional[str] = None   # e.g. "my_project.billing_export"


# ── AWS validation ────────────────────────────────────────────────────────────

@router.post("/validate/aws", summary="Validate AWS credentials")
async def validate_aws(creds: AWSCredentials) -> Dict[str, Any]:
    """
    Tests AWS credentials by calling STS GetCallerIdentity + Cost Explorer.
    Returns which services are accessible.
    """
    result: Dict[str, Any] = {
        "provider": "aws",
        "valid":    False,
        "services": {},
        "account_info": {},
        "errors": [],
    }

    try:
        import boto3
        session = boto3.Session(
            aws_access_key_id=creds.aws_access_key_id,
            aws_secret_access_key=creds.aws_secret_access_key,
            region_name=creds.aws_region,
        )

        # 1. STS — identity check (always works if keys are valid)
        try:
            sts = session.client("sts")
            identity = sts.get_caller_identity()
            result["account_info"] = {
                "account_id": identity.get("Account"),
                "user_arn":   identity.get("Arn"),
                "user_id":    identity.get("UserId"),
            }
            result["services"]["sts"] = "✅ connected"
            result["valid"] = True
        except Exception as e:
            result["errors"].append(f"STS (identity check) failed: {str(e)}")
            result["services"]["sts"] = f"❌ {str(e)}"
            return result  # no point continuing if basic auth fails

        # 2. EC2 — list instances
        try:
            ec2 = session.client("ec2")
            resp = ec2.describe_instances(
                Filters=[{"Name": "instance-state-name", "Values": ["running"]}]
            )
            count = sum(len(r["Instances"]) for r in resp.get("Reservations", []))
            result["services"]["ec2"] = f"✅ {count} running instances found"
        except Exception as e:
            result["services"]["ec2"] = f"❌ {str(e)}"
            result["errors"].append(f"EC2: {str(e)}")

        # 3. Cost Explorer
        try:
            from datetime import datetime, timedelta
            ce = session.client("ce")
            end   = datetime.utcnow()
            start = end - timedelta(days=2)
            ce.get_cost_and_usage(
                TimePeriod={
                    "Start": start.strftime("%Y-%m-%d"),
                    "End":   end.strftime("%Y-%m-%d"),
                },
                Granularity="DAILY",
                Metrics=["UnblendedCost"],
            )
            result["services"]["cost_explorer"] = "✅ accessible"
        except Exception as e:
            result["services"]["cost_explorer"] = f"❌ {str(e)}"
            result["errors"].append(f"Cost Explorer: {str(e)}")

        # 4. CloudWatch
        try:
            cw = session.client("cloudwatch")
            cw.list_metrics(Namespace="AWS/EC2", MetricName="CPUUtilization")
            result["services"]["cloudwatch"] = "✅ accessible"
        except Exception as e:
            result["services"]["cloudwatch"] = f"❌ {str(e)}"
            result["errors"].append(f"CloudWatch: {str(e)}")

        # 5. S3
        try:
            s3 = session.client("s3")
            buckets = s3.list_buckets()
            count = len(buckets.get("Buckets", []))
            result["services"]["s3"] = f"✅ {count} buckets found"
        except Exception as e:
            result["services"]["s3"] = f"❌ {str(e)}"
            result["errors"].append(f"S3: {str(e)}")

    except ImportError:
        result["errors"].append("boto3 not installed. Run: pip install boto3")

    return result


# ── Azure validation ──────────────────────────────────────────────────────────

@router.post("/validate/azure", summary="Validate Azure credentials")
async def validate_azure(creds: AzureCredentials) -> Dict[str, Any]:
    """Tests Azure credentials using Service Principal auth."""
    result: Dict[str, Any] = {
        "provider": "azure",
        "valid":    False,
        "services": {},
        "account_info": {},
        "errors": [],
    }

    try:
        from azure.identity import ClientSecretCredential

        credential = ClientSecretCredential(
            tenant_id=creds.tenant_id,
            client_id=creds.client_id,
            client_secret=creds.client_secret,
        )
        result["account_info"]["subscription_id"] = creds.subscription_id

        # 1. Resource Management — subscription check
        try:
            from azure.mgmt.resource import SubscriptionClient
            sub_client = SubscriptionClient(credential)
            sub = sub_client.subscriptions.get(creds.subscription_id)
            result["account_info"]["subscription_name"] = sub.display_name
            result["account_info"]["state"]             = sub.state
            result["services"]["subscription"] = "✅ connected"
            result["valid"] = True
        except Exception as e:
            result["errors"].append(f"Subscription check failed: {str(e)}")
            result["services"]["subscription"] = f"❌ {str(e)}"
            return result

        # 2. Compute — list VMs
        try:
            from azure.mgmt.compute import ComputeManagementClient
            compute = ComputeManagementClient(credential, creds.subscription_id)
            vms = list(compute.virtual_machines.list_all())
            result["services"]["compute"] = f"✅ {len(vms)} VMs found"
        except Exception as e:
            result["services"]["compute"] = f"❌ {str(e)}"
            result["errors"].append(f"Compute: {str(e)}")

        # 3. Cost Management
        try:
            from azure.mgmt.costmanagement import CostManagementClient
            from azure.mgmt.costmanagement.models import (
                QueryDefinition, QueryTimePeriod, QueryDataset
            )
            from datetime import datetime, timedelta
            cost_client = CostManagementClient(credential)
            scope = f"/subscriptions/{creds.subscription_id}"
            end   = datetime.utcnow() - timedelta(days=1)
            start = end - timedelta(days=2)
            cost_client.query.usage(scope, QueryDefinition(
                type="Usage",
                timeframe="Custom",
                time_period=QueryTimePeriod(from_property=start, to=end),
                dataset=QueryDataset(granularity="Daily"),
            ))
            result["services"]["cost_management"] = "✅ accessible"
        except Exception as e:
            result["services"]["cost_management"] = f"❌ {str(e)}"
            result["errors"].append(f"Cost Management: {str(e)}")

        # 4. Monitor
        try:
            from azure.mgmt.monitor import MonitorManagementClient
            MonitorManagementClient(credential, creds.subscription_id)
            result["services"]["monitor"] = "✅ accessible"
        except Exception as e:
            result["services"]["monitor"] = f"❌ {str(e)}"
            result["errors"].append(f"Monitor: {str(e)}")

        # 5. Storage
        try:
            from azure.mgmt.storage import StorageManagementClient
            storage = StorageManagementClient(credential, creds.subscription_id)
            accounts = list(storage.storage_accounts.list())
            result["services"]["storage"] = f"✅ {len(accounts)} storage accounts found"
        except Exception as e:
            result["services"]["storage"] = f"❌ {str(e)}"
            result["errors"].append(f"Storage: {str(e)}")

    except ImportError:
        result["errors"].append("Azure SDK not installed. Run: pip install azure-identity azure-mgmt-resource azure-mgmt-compute azure-mgmt-costmanagement")

    return result


# ── GCP validation ────────────────────────────────────────────────────────────

@router.post("/validate/gcp", summary="Validate GCP credentials")
async def validate_gcp(creds: GCPCredentials) -> Dict[str, Any]:
    """Tests GCP credentials using service account JSON."""
    result: Dict[str, Any] = {
        "provider": "gcp",
        "valid":    False,
        "services": {},
        "account_info": {},
        "errors": [],
    }

    try:
        import google.auth
        import google.oauth2.service_account as sa

        if creds.credentials_file:
            credentials = sa.Credentials.from_service_account_file(
                creds.credentials_file,
                scopes=["https://www.googleapis.com/auth/cloud-platform"],
            )
            result["account_info"]["service_account"] = credentials.service_account_email
        else:
            credentials, project = google.auth.default()
            result["account_info"]["auth_type"] = "application_default"

        result["account_info"]["project_id"] = creds.project_id

        # 1. Compute Engine — list instances
        try:
            from google.cloud import compute_v1
            if creds.credentials_file:
                client = compute_v1.InstancesClient(credentials=credentials)
            else:
                client = compute_v1.InstancesClient()
            agg   = client.aggregated_list(project=creds.project_id)
            count = sum(
                len(list(r.instances or []))
                for _, r in agg
            )
            result["services"]["compute"] = f"✅ {count} running instances found"
            result["valid"] = True
        except Exception as e:
            result["services"]["compute"] = f"❌ {str(e)}"
            result["errors"].append(f"Compute: {str(e)}")

        # 2. Cloud Storage
        try:
            from google.cloud import storage as gcs
            if creds.credentials_file:
                client = gcs.Client(project=creds.project_id, credentials=credentials)
            else:
                client = gcs.Client(project=creds.project_id)
            buckets = list(client.list_buckets())
            result["services"]["storage"] = f"✅ {len(buckets)} buckets found"
        except Exception as e:
            result["services"]["storage"] = f"❌ {str(e)}"
            result["errors"].append(f"Storage: {str(e)}")

        # 3. BigQuery billing export
        if creds.billing_dataset:
            try:
                from google.cloud import bigquery
                if creds.credentials_file:
                    bq = bigquery.Client(project=creds.project_id, credentials=credentials)
                else:
                    bq = bigquery.Client(project=creds.project_id)
                test = f"SELECT COUNT(*) as cnt FROM `{creds.billing_dataset}` LIMIT 1"
                rows = list(bq.query(test).result())
                result["services"]["billing_export"] = f"✅ BigQuery billing export accessible (rows: {rows[0].cnt:,})"
            except Exception as e:
                result["services"]["billing_export"] = f"❌ {str(e)}"
                result["errors"].append(f"BigQuery billing: {str(e)}")
        else:
            result["services"]["billing_export"] = "⚠️  GCP_BILLING_DATASET not provided — set it to enable real cost data"

        # 4. Cloud Monitoring
        try:
            from google.cloud import monitoring_v3
            if creds.credentials_file:
                mon = monitoring_v3.MetricServiceClient(credentials=credentials)
            else:
                mon = monitoring_v3.MetricServiceClient()
            result["services"]["monitoring"] = "✅ accessible"
        except Exception as e:
            result["services"]["monitoring"] = f"❌ {str(e)}"
            result["errors"].append(f"Monitoring: {str(e)}")

    except ImportError:
        result["errors"].append("GCP SDK not installed. Run: pip install google-cloud-compute google-cloud-storage google-cloud-monitoring google-auth")

    return result


# ── Status of currently configured credentials ────────────────────────────────

@router.get("/status", summary="Check which cloud providers are connected")
async def credentials_status() -> Dict[str, Any]:
    """
    Returns connection status of AWS, Azure, GCP using credentials
    from the current .env / environment variables.
    """
    from config.settings import settings

    def check_aws() -> Dict:
        if not settings.AWS_ACCESS_KEY_ID or settings.AWS_ACCESS_KEY_ID.startswith("your-"):
            return {"connected": False, "reason": "Credentials not configured in .env"}
        try:
            from cloud.aws.cost    import AWSCostAdapter
            from cloud.aws.compute import AWSComputeAdapter
            cost    = AWSCostAdapter(settings.AWS_ACCESS_KEY_ID, settings.AWS_SECRET_ACCESS_KEY, settings.AWS_DEFAULT_REGION)
            compute = AWSComputeAdapter(settings.AWS_ACCESS_KEY_ID, settings.AWS_SECRET_ACCESS_KEY, settings.AWS_DEFAULT_REGION)
            return {
                "connected":    cost.is_real or compute.is_real,
                "cost_api":     "real" if cost.is_real    else "mock",
                "compute_api":  "real" if compute.is_real else "mock",
                "region":       settings.AWS_DEFAULT_REGION,
            }
        except Exception as e:
            return {"connected": False, "reason": str(e)}

    def check_azure() -> Dict:
        if not settings.AZURE_SUBSCRIPTION_ID or settings.AZURE_SUBSCRIPTION_ID.startswith("your-"):
            return {"connected": False, "reason": "Credentials not configured in .env"}
        try:
            from cloud.azure.cost    import AzureCostAdapter
            from cloud.azure.compute import AzureComputeAdapter
            cost    = AzureCostAdapter(settings.AZURE_SUBSCRIPTION_ID, settings.AZURE_TENANT_ID, settings.AZURE_CLIENT_ID, settings.AZURE_CLIENT_SECRET)
            compute = AzureComputeAdapter(settings.AZURE_SUBSCRIPTION_ID, settings.AZURE_TENANT_ID, settings.AZURE_CLIENT_ID, settings.AZURE_CLIENT_SECRET)
            return {
                "connected":   cost.is_real or compute.is_real,
                "cost_api":    "real" if cost.is_real    else "mock",
                "compute_api": "real" if compute.is_real else "mock",
            }
        except Exception as e:
            return {"connected": False, "reason": str(e)}

    def check_gcp() -> Dict:
        if not settings.GCP_PROJECT_ID or settings.GCP_PROJECT_ID.startswith("your-"):
            return {"connected": False, "reason": "Credentials not configured in .env"}
        try:
            from cloud.gcp.cost    import GCPCostAdapter
            from cloud.gcp.compute import GCPComputeAdapter
            cost    = GCPCostAdapter(settings.GCP_PROJECT_ID, settings.GCP_CREDENTIALS_FILE, settings.GCP_REGION)
            compute = GCPComputeAdapter(settings.GCP_PROJECT_ID, settings.GCP_CREDENTIALS_FILE, settings.GCP_REGION)
            return {
                "connected":   cost.is_real or compute.is_real,
                "cost_api":    "real" if cost.is_real    else "mock (set GCP_BILLING_DATASET for real billing)",
                "compute_api": "real" if compute.is_real else "mock",
            }
        except Exception as e:
            return {"connected": False, "reason": str(e)}

    aws   = check_aws()
    azure = check_azure()
    gcp   = check_gcp()

    any_real = aws.get("connected") or azure.get("connected") or gcp.get("connected")

    return {
        "aws":        aws,
        "azure":      azure,
        "gcp":        gcp,
        "mode":       "real" if any_real else "demo",
        "message":    (
            "✅ Connected to real cloud accounts — recommendations will use live data."
            if any_real else
            "ℹ️  No cloud credentials configured — running in demo mode with mock data."
        ),
    }
