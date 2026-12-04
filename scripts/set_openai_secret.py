"""Store the OpenAI key in the Sandbox Group secret store (one-time admin step).

Reads OPENAI_API_KEY and the AZURE_* settings from the environment or .env and
signs in with your Azure CLI login. The web app never sees the key; sandboxes
receive it only as an Authorization header added by the egress proxy.

    python scripts/set_openai_secret.py
"""

import asyncio
import os

from azure.containerapps.sandbox import endpoint_for_region
from azure.containerapps.sandbox.aio import SandboxGroupClient
from azure.identity.aio import AzureCliCredential
from dotenv import load_dotenv

from sandbox_aca.workflow import OPENAI_SECRET_ID, OPENAI_SECRET_KEY


async def main() -> None:
    load_dotenv()
    key = os.environ["OPENAI_API_KEY"].strip()
    async with AzureCliCredential() as credential:
        client = SandboxGroupClient(
            endpoint_for_region(os.getenv("AZURE_REGION", "eastus")),
            credential,
            subscription_id=os.environ["AZURE_SUBSCRIPTION_ID"],
            resource_group=os.environ["AZURE_RESOURCE_GROUP"],
            sandbox_group=os.environ["AZURE_SANDBOX_GROUP"],
        )
        async with client:
            await client.upsert_secret(
                OPENAI_SECRET_ID, {OPENAI_SECRET_KEY: f"Bearer {key}"}
            )
    print(f"Stored secret '{OPENAI_SECRET_ID}' in the Sandbox Group.")


if __name__ == "__main__":
    asyncio.run(main())
