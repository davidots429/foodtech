# Combined performance probes

These are finite, synthetic validation images for the standardization storage and customer-screen freshness measurements. They are not application service images and do not deploy anything.

The manual main-only publisher takes a reviewed source SHA, a synthetic run UUID, and the SHA-256 of its precomputed workload. It regenerates the workload from tracked synthetic fixtures and the C# generator. Any mismatch stops the workflow before AWS credentials are obtained. All three images are built and checked before publication uses the existing Mock and maintenance ECR roles. The publication receipts contain immutable registry digests and registry-reported sizes. A receipt is not a vulnerability disposition or execution approval.

Account and runtime material are not committed. An isolated Fargate task definition must provide the reviewed account and exact experiment resources at execution time. The browser probe uses two synthetic owner scopes, no external model and no production login.
