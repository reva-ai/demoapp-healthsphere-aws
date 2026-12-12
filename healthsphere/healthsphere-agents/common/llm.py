"""Bedrock chat model for the LangGraph agents.

Prefers the runtime's IAM execution role — no keys anywhere. Static Bedrock
credentials are an escape hatch for an account where the execution role cannot
be granted `bedrock:InvokeModel`, or where Bedrock lives in a different account
from the runtime.

If you can use the execution role, do. Static keys here are long-lived, land in
the runtime's environment block (anyone with `GetAgentRuntime` can read them),
and have to be rotated by hand. They are scoped to the Bedrock client only —
they do not become the container's ambient identity, so every other AWS call
still runs as the execution role.
"""

import os

import boto3
from langchain_aws import ChatBedrockConverse
from langchain_openai import AzureChatOpenAI, ChatOpenAI

# Read off `aws bedrock list-inference-profiles` IN THIS ACCOUNT. Note the ID
# has NO date suffix and NO -v1:0 — the dated form is a different profile and
# fails with "The provided model identifier is invalid", which reads like a
# permissions or region problem and is neither.
#
# Inference profiles are per-account. Moving accounts can invalidate this id
# even though the model is the same, so it is overridable with HS_MODEL_ID.
DEFAULT_MODEL_ID = "us.anthropic.claude-sonnet-4-6"


def _bedrock_client(region: str):
    """A Bedrock runtime client, using static keys ONLY if they are set.

    Returns None when no static credentials are configured, which leaves
    ChatBedrockConverse to resolve the execution role as before.
    """
    key = os.environ.get("HS_BEDROCK_ACCESS_KEY_ID", "").strip()
    secret = os.environ.get("HS_BEDROCK_SECRET_ACCESS_KEY", "").strip()
    if not key or not secret:
        return None

    # A separate session, not the default one: the credentials apply to this
    # client and nothing else. Setting AWS_ACCESS_KEY_ID in the environment
    # instead would repoint EVERY AWS call in the container — including the
    # AgentCore calls that must keep running as the execution role.
    session = boto3.session.Session(
        aws_access_key_id=key,
        aws_secret_access_key=secret,
        # Optional, and only meaningful for temporary credentials.
        aws_session_token=os.environ.get("HS_BEDROCK_SESSION_TOKEN") or None,
        region_name=region,
    )
    return session.client("bedrock-runtime", region_name=region)


def load_llm():
    # Local dev only, SDK mode (no gateway): HS_LLM_PROVIDER=azure-direct calls
    # the same underlying Azure Foundry resource other demos use, but directly
    # — no LiteLLM, no gateway, no second Reva enforcement layer in the path.
    # The only guardrail/policy enforcement on this call is HealthSphere's own
    # HS_AUTHZ_MODE PDP evaluation, nothing else.
    if (os.environ.get("HS_LLM_PROVIDER") or "").strip().lower() == "azure-direct":
        return AzureChatOpenAI(
            azure_endpoint=os.environ["AZURE_OPENAI_ENDPOINT"],
            azure_deployment=os.environ.get("HS_MODEL_ID", "gpt-4-1-mini-demo"),
            api_version=os.environ.get("AZURE_OPENAI_API_VERSION", "2024-12-01-preview"),
            api_key=os.environ["AZURE_OPENAI_API_KEY"],
            temperature=0,
        )

    # Kept for completeness; not used by default — routes through a LiteLLM
    # gateway, which may carry its OWN unrelated Reva enforcement plugin (see
    # securebank-sdk's litellm_config.yaml). Don't use this for guardrail
    # testing against a DIFFERENT store than whatever that gateway enforces.
    if (os.environ.get("HS_LLM_PROVIDER") or "").strip().lower() == "openai":
        return ChatOpenAI(
            model=os.environ.get("HS_MODEL_ID", "gpt-4-1-mini-demo"),
            base_url=os.environ.get("OPENAI_BASE_URL", "http://localhost:4010/v1"),
            api_key=os.environ.get("OPENAI_API_KEY", ""),
            temperature=0,
        )

    # Bedrock may live in a different region from the runtime.
    region = (os.environ.get("HS_BEDROCK_REGION")
              or os.environ.get("AWS_REGION", "us-west-2"))
    client = _bedrock_client(region)
    kwargs = {
        "model": os.environ.get("HS_MODEL_ID", DEFAULT_MODEL_ID),
        "region_name": region,
        "temperature": 0,
    }
    if client is not None:
        kwargs["client"] = client
    return ChatBedrockConverse(**kwargs)
