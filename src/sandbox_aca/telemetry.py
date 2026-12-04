"""Application Insights via Azure Monitor OpenTelemetry.

Import this module before FastAPI so request tracing is instrumented. It does
nothing unless APPLICATIONINSIGHTS_CONNECTION_STRING is set.
"""

import logging
import os

from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO)
logging.getLogger("azure").setLevel(logging.WARNING)  # hide per-request SDK logs

if os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING"):
    from azure.monitor.opentelemetry import configure_azure_monitor

    configure_azure_monitor(
        logger_name="sandbox_aca",  # send only this app's logs, not library noise
        enable_live_metrics=True,
    )
