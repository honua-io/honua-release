"""A small stack that does, inside the restored install, what the restore guide asks before its server opens.

It ends the credentials the snapshot carried and copies the earlier install's files. The database owner's password
reaches only the database client's container, through the restored install's own execution role, as it does in the
install itself. The gate roles may not read it.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from runs_itself_install import WORKLOAD_BOUNDARY

INVALIDATION_SERVICE = "InvalidationService"
POSTGRES_CLIENT_MAPPING = ("Mappings", "Published", "PostgresClient", "Image")
TEXT_PARAMETERS = ("Cluster", "TaskSecurityGroupId", "LogGroupName", "ExecutionRoleArn", "DatabaseHost",
                   "DatabaseOwnerSecretArn", "SourceBucket", "SourceKeyArn", "TargetBucket", "TargetKeyArn")
INVALIDATION_SCRIPT = """\
psql --no-psqlrc --set=ON_ERROR_STOP=1 <<'SQL'
BEGIN;
DELETE FROM honua.operation_secrets;
DELETE FROM honua.security_tokens WHERE kind <> 'PortalPrincipalRevocation';
COMMIT;
SQL
remaining="$(psql --no-psqlrc -At --set=ON_ERROR_STOP=1 <<'SQL'
SELECT (SELECT count(*) FROM honua.operation_secrets)
     + (SELECT count(*) FROM honua.security_tokens WHERE kind <> 'PortalPrincipalRevocation');
SQL
)"
echo "restored credentials remaining: $remaining"
[ "$remaining" = 0 ]
touch /tmp/invalidated
exec sleep 86400
"""
# The restored database can end before the audit chain head, so the guide leaves the earlier head behind.
COPY_FILES_CODE = """\
import boto3, cfnresponse

LEFT_BEHIND = "audit-chain/head.json"

def copy_files(source, target):
    s3, copied = boto3.client("s3"), 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=source):
        for key in (item["Key"] for item in page.get("Contents", [])):
            if not key.endswith(LEFT_BEHIND):
                s3.copy_object(Bucket=target, Key=key, CopySource={"Bucket": source, "Key": key})
                copied += 1
    return copied

def handler(event, context):
    status, data = cfnresponse.SUCCESS, {}
    try:
        if event["RequestType"] == "Create":
            wanted = event["ResourceProperties"]
            data["Copied"] = str(copy_files(wanted["Source"], wanted["Target"]))
    except Exception as error:
        print(f"copy failed: {error}")
        status = cfnresponse.FAILED
    cfnresponse.send(event, context, status, data, "restored-files")
"""


def steps_parameters(installs: dict[str, dict[str, str]], database_host: str, account: str) -> dict[str, str]:
    """Where the steps work, from the resources and outputs of the source and the restored install."""
    source, restored = installs["source"], installs["restored"]
    return {
        "Cluster": restored["Cluster"], "SubnetIds": restored["PrivateSubnetIds"],
        "TaskSecurityGroupId": restored["TaskSecurityGroupId"], "LogGroupName": restored["ApplicationLogs"],
        "ExecutionRoleArn": f"arn:aws:iam::{account}:role/{restored['ExecutionRole']}",
        "DatabaseHost": database_host, "DatabaseOwnerSecretArn": source["RestoreSecretArns"].split(",")[0],
        "SourceBucket": source["FilesBucketName"], "SourceKeyArn": source["StackEncryptionKeyArn"],
        "TargetBucket": restored["FilesBucketName"], "TargetKeyArn": restored["StackEncryptionKeyArn"]}


def write_steps_template(journal_dir: Path) -> Path:
    """Write the template with the database client image that the installed template names."""
    image: Any = json.loads((journal_dir / "disposable.json").read_text(encoding="utf-8"))
    for name in POSTGRES_CLIENT_MAPPING:
        image = image[name]
    written = journal_dir / "restore-steps.json"
    written.write_text(json.dumps(steps_template(image), indent=2) + "\n", encoding="utf-8")
    return written


def steps_template(client_image: str) -> dict[str, Any]:
    parameters = {name: {"Type": "String"} for name in TEXT_PARAMETERS}
    return {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": "Restore drill: ends restored credentials and copies files before the restored server opens",
        "Parameters": {**parameters, "SubnetIds": {"Type": "CommaDelimitedList"}},
        "Resources": {**_invalidation(client_image), **_file_copy()},
        "Outputs": {"FilesCopied": {"Value": {"Fn::GetAtt": ["Files", "Copied"]}}}}


def _invalidation(client_image: str) -> dict[str, Any]:
    environment = {"PGHOST": {"Ref": "DatabaseHost"}, "PGPORT": "5432", "PGDATABASE": "honua", "PGUSER": "honua",
                   "PGSSLMODE": "require", "PGCONNECT_TIMEOUT": "30"}
    container = {
        "Name": "invalidation", "Image": client_image, "Essential": True, "EntryPoint": ["/bin/sh"],
        "Command": ["-ec", INVALIDATION_SCRIPT],
        "Environment": [{"Name": name, "Value": value} for name, value in environment.items()],
        "Secrets": [{"Name": "PGPASSWORD", "ValueFrom": {"Fn::Sub": "${DatabaseOwnerSecretArn}:password::"}}],
        "HealthCheck": {"Command": ["CMD-SHELL", "test -f /tmp/invalidated"], "Interval": 10, "Retries": 10,
                        "StartPeriod": 60},
        "LogConfiguration": {"LogDriver": "awslogs", "Options": {
            "awslogs-group": {"Ref": "LogGroupName"}, "awslogs-region": {"Ref": "AWS::Region"},
            "awslogs-stream-prefix": "restore-steps"}}}
    return {
        "InvalidationTask": {"Type": "AWS::ECS::TaskDefinition", "Properties": {
            "RequiresCompatibilities": ["FARGATE"], "NetworkMode": "awsvpc", "Cpu": "256", "Memory": "512",
            "RuntimePlatform": {"CpuArchitecture": "ARM64", "OperatingSystemFamily": "LINUX"},
            "ExecutionRoleArn": {"Ref": "ExecutionRoleArn"}, "ContainerDefinitions": [container]}},
        INVALIDATION_SERVICE: {"Type": "AWS::ECS::Service", "Properties": {
            "Cluster": {"Ref": "Cluster"}, "TaskDefinition": {"Ref": "InvalidationTask"}, "LaunchType": "FARGATE",
            "DesiredCount": 1, "PropagateTags": "SERVICE",
            "DeploymentConfiguration": {"DeploymentCircuitBreaker": {"Enable": True, "Rollback": False}},
            "NetworkConfiguration": {"AwsvpcConfiguration": {
                "AssignPublicIp": "DISABLED", "Subnets": {"Ref": "SubnetIds"},
                "SecurityGroups": [{"Ref": "TaskSecurityGroupId"}]}}}}}


def _file_copy() -> dict[str, Any]:
    source, target = "arn:${AWS::Partition}:s3:::${SourceBucket}", "arn:${AWS::Partition}:s3:::${TargetBucket}"
    statements = [
        {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": {"Fn::Sub": source}},
        {"Effect": "Allow", "Action": ["s3:GetObject", "s3:GetObjectTagging"], "Resource": {"Fn::Sub": f"{source}/*"}},
        {"Effect": "Allow", "Action": ["s3:PutObject", "s3:PutObjectTagging"], "Resource": {"Fn::Sub": f"{target}/*"}},
        {"Effect": "Allow", "Action": ["kms:Decrypt", "kms:GenerateDataKey"],
         "Resource": [{"Ref": "SourceKeyArn"}, {"Ref": "TargetKeyArn"}]},
        {"Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
         "Resource": {"Fn::GetAtt": ["CopyLogs", "Arn"]}}]
    return {
        "CopyLogs": {"Type": "AWS::Logs::LogGroup", "Properties": {
            "LogGroupName": {"Fn::Sub": "/honua/${AWS::StackName}/copy-files"}, "RetentionInDays": 1}},
        "CopyRole": {"Type": "AWS::IAM::Role", "Properties": {
            "PermissionsBoundary": {"Fn::Sub": f"arn:${{AWS::Partition}}:iam::${{AWS::AccountId}}:policy/{WORKLOAD_BOUNDARY}"},
            "AssumeRolePolicyDocument": {"Version": "2012-10-17", "Statement": [{
                "Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]},
            "Policies": [{"PolicyName": "copy-files", "PolicyDocument": {
                "Version": "2012-10-17", "Statement": statements}}]}},
        "CopyFunction": {"Type": "AWS::Lambda::Function", "Properties": {
            "Runtime": "python3.13", "Handler": "index.handler", "Timeout": 900, "MemorySize": 256,
            "Role": {"Fn::GetAtt": ["CopyRole", "Arn"]}, "LoggingConfig": {"LogGroup": {"Ref": "CopyLogs"}},
            "Code": {"ZipFile": COPY_FILES_CODE}}},
        "Files": {"Type": "Custom::RestoredFiles", "Properties": {
            "ServiceToken": {"Fn::GetAtt": ["CopyFunction", "Arn"]}, "ServiceTimeout": 930,
            "Source": {"Ref": "SourceBucket"}, "Target": {"Ref": "TargetBucket"}}}}
