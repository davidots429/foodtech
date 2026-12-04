"""Dedicated Fargate entry point for synthetic S3 and journal evidence only."""

from .s3_recovery_verification_worker import main


if __name__ == "__main__":
    raise SystemExit(main(synthetic_s3_only=True))
