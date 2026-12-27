#!/usr/bin/env python3
"""CDK app entry point for the PyNightSky API infrastructure."""
import os

import aws_cdk as cdk

from lambda_api_stack import LambdaApiStack
from cicd_stack import CicdStack
from warmer_stack import WarmerStack
from provider_health_stack import ProviderHealthStack
from feature_flags_stack import FeatureFlagsStack

app = cdk.App()
_env = cdk.Environment(
    account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
    region=os.environ.get("CDK_DEFAULT_REGION", "us-east-1"),
)

# Lambda + CloudFront is the live compute platform.
LambdaApiStack(app, "PyNightSkyLambda", env=_env)

# Keyless GitHub Actions deploys (OIDC provider + scoped deploy role). Deployed by hand
# with GITHUB_REPO and GITHUB_REPO_ID set to the repo that runs the deploy workflow.
if os.environ.get("GITHUB_REPO") and os.environ.get("GITHUB_REPO_ID"):
    CicdStack(app, "PyNightSkyCicd", env=_env)

# Scheduled TLE cache warmer (EventBridge → Lambda → DynamoDB).
WarmerStack(app, "PyNightSkyWarmer", env=_env)

# Weather provider health monitor (EventBridge → Lambda → DynamoDB + alarms).
ProviderHealthStack(app, "PyNightSkyProviderHealth", env=_env)

# Operator-controlled runtime feature flags (storage only — see feature_flags_stack.py).
FeatureFlagsStack(app, "PyNightSkyFeatureFlags", env=_env)

# NOTE: the App Runner deployment (PyNightSkyStack in pynightsky_stack.py) was retired
# and destroyed once the Lambda+CloudFront path was verified (M4.7). The class is kept
# as reference but is intentionally NOT instantiated, so `cdk deploy` won't resurrect it.

app.synth()
