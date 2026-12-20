"""Idempotent AWS deployment for stacpipe: private bucket, IAM role, arm64 Lambda, Function URL.

Requires AWS credentials with permission to manage S3, IAM, and Lambda.
Usage: uv run --extra cloud python deploy/deploy.py --bucket <globally-unique-bucket> [--prefix ard]
Not exercised by the test suite; the local build does not contact AWS.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _bucket(s3, name: str, region: str) -> None:
    try:
        s3.head_bucket(Bucket=name)
    except Exception as exc:
        if "404" not in str(exc) and "NoSuchBucket" not in str(exc) and "NotFound" not in str(exc):
            raise
        args = {"Bucket": name}
        if region != "us-east-1":
            args["CreateBucketConfiguration"] = {"LocationConstraint": region}
        s3.create_bucket(**args)
    s3.put_public_access_block(
        Bucket=name,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True,
            "IgnorePublicAcls": True,
            "BlockPublicPolicy": True,
            "RestrictPublicBuckets": True,
        },
    )


def _role(iam, role_name: str, bucket: str) -> str:
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}
        ],
    }
    try:
        role = iam.get_role(RoleName=role_name)["Role"]["Arn"]
    except iam.exceptions.NoSuchEntityException:
        role = iam.create_role(
            RoleName=role_name, AssumeRolePolicyDocument=json.dumps(trust), Description="stacpipe Lambda role"
        )["Role"]["Arn"]
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                "Resource": f"arn:aws:s3:::{bucket}/*",
            },
            {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": f"arn:aws:s3:::{bucket}"},
        ],
    }
    iam.put_role_policy(RoleName=role_name, PolicyName="stacpipe-s3-access", PolicyDocument=json.dumps(policy))
    iam.attach_role_policy(
        RoleName=role_name, PolicyArn="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
    )
    return role


def _wait_active(lambda_client, function_name: str, timeout_s: int = 120) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        config = lambda_client.get_function(FunctionName=function_name)["Configuration"]
        if config.get("State") == "Active" and config.get("LastUpdateStatus") in (None, "Successful"):
            return
        time.sleep(2)
    raise RuntimeError(f"Lambda {function_name} did not become active within {timeout_s}s")


def _function(lambda_client, args, role_arn: str, code: dict) -> str:
    env = {
        "Variables": {
            "STACPIPE_OUTPUT_PREFIX": f"s3://{args.bucket}/{args.prefix}".rstrip("/"),
            "STACPIPE_MAX_ITEMS": str(args.max_items),
        }
    }
    settings = {
        "Runtime": "python3.12",
        "Role": role_arn,
        "Handler": "handler.handler",
        "Architectures": ["arm64"],
        "MemorySize": args.memory,
        "Timeout": args.timeout,
        "Environment": env,
    }
    try:
        existing = lambda_client.get_function(FunctionName=args.function)["Configuration"]
    except lambda_client.exceptions.ResourceNotFoundException:
        existing = None

    if existing is None:
        for attempt in range(6):
            try:
                lambda_client.create_function(FunctionName=args.function, Code=code, Publish=False, **settings)
                break
            except lambda_client.exceptions.InvalidParameterValueException as exc:
                # IAM role propagation can lag immediately after role creation.
                if "cannot be assumed" not in str(exc).lower() or attempt == 5:
                    raise
                time.sleep(5)
    else:
        lambda_client.update_function_code(FunctionName=args.function, Publish=False, **code)
        _wait_active(lambda_client, args.function)
        # Architectures is create-only and rejected by UpdateFunctionConfiguration.
        config = {key: value for key, value in settings.items() if key != "Architectures"}
        lambda_client.update_function_configuration(FunctionName=args.function, **config)
    _wait_active(lambda_client, args.function)
    lambda_client.put_function_concurrency(FunctionName=args.function, ReservedConcurrentExecutions=1)
    return lambda_client.get_function(FunctionName=args.function)["Configuration"]["FunctionArn"]


def _function_url(lambda_client, function_name: str) -> str:
    try:
        url = lambda_client.get_function_url_config(FunctionName=function_name)["FunctionUrl"]
    except lambda_client.exceptions.ResourceNotFoundException:
        url = lambda_client.create_function_url_config(
            FunctionName=function_name, AuthType="NONE", InvokeMode="BUFFERED"
        )["FunctionUrl"]
    try:
        # AuthType=NONE still needs a resource policy statement before the URL is callable.
        lambda_client.add_permission(
            FunctionName=function_name,
            StatementId="FunctionURLAllowPublicAccess",
            Action="lambda:InvokeFunctionUrl",
            Principal="*",
            FunctionUrlAuthType="NONE",
        )
    except lambda_client.exceptions.ResourceConflictException:
        pass
    return url


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--prefix", default="")
    parser.add_argument("--function", default="stacpipe")
    parser.add_argument("--role", default="stacpipe-lambda-role")
    parser.add_argument("--region", default="us-west-2")
    parser.add_argument("--zip", default=str(REPO_ROOT / "dist" / "stacpipe-lambda.zip"))
    parser.add_argument("--max-items", type=int, default=10)
    parser.add_argument("--memory", type=int, default=1024)
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args(argv)

    zip_path = Path(args.zip)
    if not zip_path.is_file():
        raise SystemExit(f"{zip_path} not found; run deploy/package.py first")
    zip_bytes = zip_path.read_bytes()

    import boto3

    s3 = boto3.client("s3", region_name=args.region)
    iam = boto3.client("iam", region_name=args.region)
    lambda_client = boto3.client("lambda", region_name=args.region)

    _bucket(s3, args.bucket, args.region)
    if len(zip_bytes) > 50 * 1024 * 1024:
        # Direct upload is capped at 50 MB; Lambda accepts larger zips from S3 (up to 250 MB).
        code_key = f"_deploy/{args.function}-{zip_path.name}"
        s3.put_object(Bucket=args.bucket, Key=code_key, Body=zip_bytes)
        code = {"S3Bucket": args.bucket, "S3Key": code_key}
    else:
        code = {"ZipFile": zip_bytes}
    role_arn = _role(iam, args.role, args.bucket)
    function_arn = _function(lambda_client, args, role_arn, code)
    url = _function_url(lambda_client, args.function)
    print(
        json.dumps(
            {
                "bucket": args.bucket,
                "output_prefix": f"s3://{args.bucket}/{args.prefix}".rstrip("/"),
                "function_arn": function_arn,
                "function_url": url,
                "zip_mb": round(len(zip_bytes) / (1024 * 1024), 2),
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
