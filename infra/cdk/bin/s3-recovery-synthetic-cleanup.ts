import * as iam from "aws-cdk-lib/aws-iam";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Construct } from "constructs";

const keyPrefix = "trial/restore-v1/";
const keys = [keyPrefix + "replaced.txt", keyPrefix + "deleted.txt"] as const;

type Row = { key: string; version_id: string; delete_marker: boolean };

export function syntheticCleanupScope(scope: Construct, account: string, run: string | undefined) {
  const raw = scope.node.tryGetContext("s3RecoverySyntheticCleanupVersions");
  const operator = scope.node.tryGetContext("s3RecoverySyntheticCleanupOperatorRoleArn");
  if (raw === undefined && operator === undefined) return undefined;
  const pattern = new RegExp(`^arn:aws:iam::${account}:role/(?:[A-Za-z0-9+=,.@_-]+/)*[A-Za-z0-9+=,.@_-]{1,64}$`);
  if (!run || typeof raw !== "string" || raw.length > 24_576 || typeof operator !== "string" || !pattern.test(operator)) {
    throw new Error("Synthetic cleanup requires one exact fixture, reviewed receipts, and a same-account operator role");
  }
  const roleName = `foodtech-synrestore-${run}-clean`;
  const arn = `arn:aws:iam::${account}:role/${roleName}`;
  if (operator === arn) throw new Error("Synthetic cleanup operator must be distinct from the cleanup role");
  const source = `foodtech-rf-${run}-src-dev`;
  const restored = `foodtech-rf-${run}-dst-dev`;
  const input: unknown = JSON.parse(raw);
  if (!input || typeof input !== "object" || Array.isArray(input)
      || Object.keys(input).length !== 2 || !Object.hasOwn(input, source) || !Object.hasOwn(input, restored)) {
    throw new Error("Synthetic cleanup requires the exact two same-run bucket inventories");
  }
  const inventory = input as Record<string, unknown>;
  let versionCharacters = 0;
  const bucketVersions: Record<string, Map<string, string[]>> = {};
  for (const [bucket, replacedVersions] of [[source, 3], [restored, 2]] as const) {
    const counts = new Map<string, number>();
    const versions = new Map<string, string[]>();
    const seen = new Set<string>();
    const rows = inventory[bucket];
    if (!Array.isArray(rows) || rows.length !== replacedVersions + 2) {
      throw new Error("Synthetic cleanup requires every original version and delete marker receipt");
    }
    for (const row of rows as Row[]) {
      if (!row || typeof row !== "object" || Array.isArray(row) || Object.keys(row).length !== 3
          || !keys.some(key => row.key === key) || typeof row.delete_marker !== "boolean"
          || typeof row.version_id !== "string" || !/^[\x21-\x7e]{1,1024}$/.test(row.version_id)
          || row.version_id === "null" || /[\x24{}]/.test(row.version_id)) {
        throw new Error("Invalid synthetic cleanup version receipt");
      }
      versionCharacters += row.version_id.length;
      if (versionCharacters > 1500) throw new Error("Synthetic cleanup receipts exceed the IAM policy size allowance");
      const identity = JSON.stringify([row.key, row.version_id]);
      if (seen.has(identity)) throw new Error("Duplicate synthetic cleanup receipt");
      seen.add(identity);
      const kind = JSON.stringify([row.key, row.delete_marker]);
      counts.set(kind, (counts.get(kind) ?? 0) + 1);
      versions.set(row.key, [...(versions.get(row.key) ?? []), row.version_id]);
    }
    if (counts.size !== 3 || counts.get(JSON.stringify([keys[0], false])) !== replacedVersions
        || counts.get(JSON.stringify([keys[1], false])) !== 1 || counts.get(JSON.stringify([keys[1], true])) !== 1) {
      throw new Error("Synthetic cleanup receipt shape does not match the fixture");
    }
    bucketVersions[bucket] = versions;
  }
  return { roleName, arn, operator, bucketVersions };
}

export function grantSyntheticCleanupIdentity(scope: Construct, cleanup: NonNullable<ReturnType<typeof syntheticCleanupScope>>) {
  const statements = Object.entries(cleanup.bucketVersions).flatMap(([bucket, versions]) => [
    new iam.PolicyStatement({ actions: ["s3:GetBucketLocation", "s3:GetBucketVersioning", "s3:GetBucketPolicy", "s3:GetLifecycleConfiguration",
      "s3:GetReplicationConfiguration", "s3:ListBucketVersions"],
      resources: [`arn:aws:s3:::${bucket}`] }),
    ...[...versions].map(([key, ids]) => new iam.PolicyStatement({ actions: ["s3:DeleteObjectVersion"],
      resources: [`arn:aws:s3:::${bucket}/${key}`], conditions: { StringEquals: { "s3:versionid": ids } } })),
  ]);
  const policy = new iam.ManagedPolicy(scope, "SyntheticVersionCleanupBoundary", { statements });
  return new iam.Role(scope, "SyntheticVersionCleanupRole", { roleName: cleanup.roleName,
    assumedBy: new iam.ArnPrincipal(cleanup.operator), permissionsBoundary: policy, managedPolicies: [policy] });
}

export function lockSyntheticVersionPurge(bucket: s3.Bucket,
    cleanup: ReturnType<typeof syntheticCleanupScope>, name: string) {
  const deny = (sid: string, resources: string[], conditions?: Record<string, unknown>) =>
    bucket.addToResourcePolicy(new iam.PolicyStatement({ sid, resources, conditions, effect: iam.Effect.DENY,
      principals: [new iam.AnyPrincipal()], actions: ["s3:DeleteObjectVersion"] }));
  deny("OnlyReviewedCleanupRoleDeletesVersions", [bucket.arnForObjects("*")],
    cleanup ? { ArnNotEquals: { "aws:PrincipalArn": cleanup.arn } } : undefined);
  if (!cleanup) return;
  const versions = cleanup.bucketVersions[name];
  if (!versions) throw new Error("Cleanup bucket is outside the same-run plan");
  deny("DenyUnreviewedVersionIds", [bucket.arnForObjects("*")],
    { StringNotEquals: { "s3:versionid": [...versions.values()].flat() } });
  for (const [key, ids] of versions) {
    deny(key === keys[0] ? "PinReplacedVersions" : "PinDeletedVersions", [bucket.arnForObjects(key)],
      { StringNotEquals: { "s3:versionid": ids } });
  }
}
