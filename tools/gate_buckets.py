"""Emptying and deleting a bucket that a deleted gate stack kept."""
from __future__ import annotations

from collections.abc import Collection
import json
from typing import Any

from launch_stack_aws import AwsCommandError
from launch_stack_observations import ObservationError

# Keeps one delete-objects --delete argument under the 128 KiB limit on a single command-line argument.
DELETE_OBJECTS_BATCH = 400
NO_BUCKET = frozenset({'NoSuchBucket'})


def answer_unless(aws: Any, codes: Collection[str], *command: str) -> dict | None:
    """What AWS answers, or None when it refuses with one of these error codes."""
    try:
        return aws(*command)
    except AwsCommandError as error:
        if error.error_code in codes:
            return None
        raise


def _empty_bucket(aws: Any, bucket: str) -> None:
    listing = answer_unless(aws, NO_BUCKET, 's3api', 'list-object-versions', '--bucket', bucket) or {}
    objects = [{'Key': item['Key'], 'VersionId': item['VersionId']}
               for item in [*(listing.get('Versions') or []), *(listing.get('DeleteMarkers') or [])]]
    for start in range(0, len(objects), DELETE_OBJECTS_BATCH):
        batch = {'Objects': objects[start:start + DELETE_OBJECTS_BATCH], 'Quiet': True}
        response = aws('s3api', 'delete-objects', '--bucket', bucket, '--delete', json.dumps(batch))
        if response.get('Errors'):
            raise ObservationError(f'{len(response["Errors"])} objects of the retained bucket were not deleted')


def delete_bucket(aws: Any, bucket: str) -> None:
    """Empty and delete the bucket with its policy; an object delivered meanwhile gets one more pass."""
    _empty_bucket(aws, bucket)
    try:
        answer_unless(aws, NO_BUCKET, 's3api', 'delete-bucket', '--bucket', bucket)
    except AwsCommandError as error:
        if error.error_code != 'BucketNotEmpty':
            raise
        _empty_bucket(aws, bucket)
        answer_unless(aws, NO_BUCKET, 's3api', 'delete-bucket', '--bucket', bucket)
