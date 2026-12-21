import json
import logging
from functools import cached_property
from io import BytesIO
from typing import Any, BinaryIO
from urllib.parse import quote

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from app.config import settings

logger = logging.getLogger(__name__)

# Textract job states (GetDocumentAnalysis JobStatus).
JOB_SUCCEEDED, JOB_PARTIAL, JOB_FAILED, JOB_IN_PROGRESS = (
    "SUCCEEDED",
    "PARTIAL_SUCCESS",
    "FAILED",
    "IN_PROGRESS",
)
JOB_FINISHED_OK = {JOB_SUCCEEDED, JOB_PARTIAL}


class StorageError(RuntimeError):
    """S3 answered but did not do everything that was asked (e.g. a partial bulk delete)."""


class TextractJobError(RuntimeError):
    """Textract reports that the job failed; the message is Textract's own."""


def _session() -> boto3.Session:
    # With no keys configured boto3 uses its default chain (IAM role, profile, ...).
    credentials: dict[str, str] = {}
    if settings.aws_access_key_id and settings.aws_secret_access_key:
        credentials = {
            "aws_access_key_id": settings.aws_access_key_id,
            "aws_secret_access_key": settings.aws_secret_access_key,
        }
        if settings.aws_session_token:
            credentials["aws_session_token"] = settings.aws_session_token
    return boto3.Session(region_name=settings.aws_region, **credentials)


def content_disposition(filename: str, inline: bool) -> str:
    kind = "inline" if inline else "attachment"
    ascii_name = filename.encode("ascii", "ignore").decode().replace('"', "") or "document"
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"


class AWS:
    def __init__(self) -> None:
        self.session = _session()
        self.config = Config(retries={"max_attempts": 8, "mode": "adaptive"})
        self._region_checked = False

    @cached_property
    def s3(self) -> Any:
        return self.session.client("s3", config=self.config)

    @cached_property
    def textract(self) -> Any:
        return self.session.client("textract", config=self.config)

    @cached_property
    def sqs(self) -> Any:
        return self.session.client("sqs", config=self.config)

    def put_file(self, fileobj: BinaryIO, key: str, content_type: str) -> None:
        extra: dict[str, str] = {"ContentType": content_type}
        if settings.s3_kms_key_id:
            extra.update(ServerSideEncryption="aws:kms", SSEKMSKeyId=settings.s3_kms_key_id)
        else:
            extra["ServerSideEncryption"] = "AES256"
        fileobj.seek(0)
        self.s3.upload_fileobj(fileobj, settings.s3_bucket, key, ExtraArgs=extra)

    def put_bytes(self, data: bytes, key: str, content_type: str) -> None:
        self.put_file(BytesIO(data), key, content_type)

    def get_bytes(self, key: str) -> bytes:
        body = self.s3.get_object(Bucket=settings.s3_bucket, Key=key)["Body"]
        try:
            return body.read()
        finally:
            body.close()

    def exists(self, key: str) -> bool:
        try:
            self.s3.head_object(Bucket=settings.s3_bucket, Key=key)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                return False
            raise
        return True

    def download_to(self, key: str, path: str) -> None:
        self.s3.download_file(settings.s3_bucket, key, path)

    def presigned_url(self, key: str, filename: str, content_type: str, inline: bool) -> str:
        return self.s3.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": settings.s3_bucket,
                "Key": key,
                "ResponseContentDisposition": content_disposition(filename, inline),
                "ResponseContentType": content_type,
            },
            ExpiresIn=settings.s3_presigned_url_seconds,
        )

    def delete_prefix(self, prefix: str) -> None:
        if not prefix.endswith("/"):
            prefix += "/"
        paginator = self.s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=settings.s3_bucket, Prefix=prefix):
            objects = [{"Key": item["Key"]} for item in page.get("Contents", [])]
            if not objects:
                continue
            response = self.s3.delete_objects(
                Bucket=settings.s3_bucket, Delete={"Objects": objects, "Quiet": True}
            )
            if errors := response.get("Errors"):
                raise StorageError(f"S3 could not delete {len(errors)} object(s) under {prefix}")

    def bucket_region(self) -> str:
        region = self.s3.get_bucket_location(Bucket=settings.s3_bucket).get("LocationConstraint")
        return "us-east-1" if region is None else "eu-west-1" if region == "EU" else region

    def assert_textract_region(self) -> None:
        # Textract only reads buckets in its own Region; check once per process.
        if self._region_checked:
            return
        actual = self.bucket_region()
        if actual != settings.aws_region:
            raise RuntimeError(
                f"S3 bucket is in {actual} but AWS_REGION={settings.aws_region}; "
                "Textract and the bucket must be in the same Region."
            )
        self._region_checked = True

    def start_analysis(self, key: str, token: str, job_tag: str) -> str:
        """Start an async Textract job. The same token returns the same job (idempotent)."""
        self.assert_textract_region()
        request: dict[str, Any] = {
            "DocumentLocation": {"S3Object": {"Bucket": settings.s3_bucket, "Name": key}},
            "FeatureTypes": settings.textract_features,
            "ClientRequestToken": token,
            "JobTag": job_tag,
        }
        if settings.textract_completion_mode == "sqs":
            request["NotificationChannel"] = {
                "SNSTopicArn": settings.textract_sns_topic_arn,
                "RoleArn": settings.textract_sns_role_arn,
            }
        return self.textract.start_document_analysis(**request)["JobId"]

    def analysis_status(self, job_id: str) -> tuple[str, str | None]:
        response = self.textract.get_document_analysis(JobId=job_id, MaxResults=1)
        return response["JobStatus"], response.get("StatusMessage")

    def analysis_result(self, job_id: str) -> dict[str, Any]:
        pages: list[dict[str, Any]] = []
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"JobId": job_id, "MaxResults": 1000}
            if token:
                kwargs["NextToken"] = token
            response = self.textract.get_document_analysis(**kwargs)
            status = response["JobStatus"]
            if status not in JOB_FINISHED_OK:
                raise TextractJobError(response.get("StatusMessage") or f"Textract: {status}")
            pages.append(response)
            token = response.get("NextToken")
            if not token:
                break
        warnings = [warning for page in pages for warning in page.get("Warnings") or []]
        if warnings:
            logger.warning("Textract job %s finished with warnings: %s", job_id, warnings[:5])
        return {
            "JobStatus": pages[0]["JobStatus"],
            "DocumentMetadata": pages[0].get("DocumentMetadata", {}),
            "AnalyzeDocumentModelVersion": pages[0].get("AnalyzeDocumentModelVersion"),
            "Warnings": warnings,
            "Blocks": [block for page in pages for block in page.get("Blocks", [])],
        }

    @staticmethod
    def notification(body: str) -> dict[str, Any]:
        """Decode a Textract completion message, raw or wrapped in an SNS envelope."""
        payload = json.loads(body)
        if isinstance(payload.get("Message"), str):
            payload = json.loads(payload["Message"])
        return payload


aws = AWS()
