"""The object storage calls of the fake AWS account."""
from __future__ import annotations

import json
from typing import Any

from launch_stack_aws import AwsCommandError


class FakeStorageCalls:
    """Answers for the one bucket of the install, from what its world holds."""

    def s3api_get_bucket_policy(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        assert options["--bucket"] == self.world.storage_bucket
        if self.world.bucket_policy is None:
            raise AwsCommandError("aws s3api get-bucket-policy failed (NoSuchBucketPolicy)", "NoSuchBucketPolicy")
        return {"Policy": json.dumps(self.world.bucket_policy)}

    def s3api_put_bucket_policy(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        assert options["--bucket"] == self.world.storage_bucket
        self.world.set_bucket_policy(json.loads(options["--policy"]))
        return {}

    def s3api_delete_bucket_policy(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        assert options["--bucket"] == self.world.storage_bucket
        self.world.set_bucket_policy(None)
        return {}

    def s3api_list_objects_v2(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        assert options["--bucket"] == self.world.storage_bucket
        prefix = options.get("--prefix", "")
        return {"Contents": [{"Key": key} for key in sorted(self.world.s3_objects) if key.startswith(prefix)]}

    def s3api_list_multipart_uploads(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        assert options["--bucket"] == self.world.storage_bucket
        prefix = options.get("--prefix", "")
        return {"Uploads": [
            {"Key": key, "UploadId": upload_id}
            for key, upload_id in sorted(self.world.s3_multipart_uploads.items())
            if key.startswith(prefix)
        ]}
