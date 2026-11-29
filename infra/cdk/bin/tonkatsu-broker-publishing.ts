import { CfnOutput, CfnParameter, Duration, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecr from "aws-cdk-lib/aws-ecr";
import * as iam from "aws-cdk-lib/aws-iam";
import { Construct } from "constructs";

class PrivatePublishingStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string, service: "broker" | "gateway" | "ollama" | "withdrawal" | "business-api" | "customer-web" | "admin-web" | "credential-registration") {
    super(scope, id, props);
    if (stage !== "dev" || Token.isUnresolved(this.account) ||
        !/^\d{12}$/.test(this.account) || this.region !== "ap-southeast-2") {
      throw new Error(`Private ${service} publishing requires dev and an explicit regional account`);
    }
    const target = {
      broker: ["Broker", "tonkatsu-broker-dev", "tonkatsu-broker"],
      gateway: ["Gateway", "tonkatsu-gateway-dev", "tonkatsu-gateway"],
      ollama: ["Ollama", "tonkatsu-ollama-dev", "tonkatsu-ollama"],
      withdrawal: ["WithdrawalGateway", "ai-gateway", "withdrawal-gateway"],
      "business-api": ["ClaimBusinessApi", "business-api", "claim-business-api"],
      "customer-web": ["CustomerWeb", "customer-web-dev", "customer-web"],
      "admin-web": ["AdminWeb", "admin-web-dev", "admin-web"],
      "credential-registration": ["CredentialRegistration", "credential-registration", "credential-registration"],
    }[service];
    const [prefix, image, workload] = target;
    const repositoryName = `foodtech/${image}`;
    const roleName = `foodtech-${workload}-publish-dev`;
    const provider = new CfnParameter(this, "GitHubOidcProviderArn", {
      type: "String",
      allowedPattern: `^arn:aws:iam::${this.account}:oidc-provider/token[.]actions[.]githubusercontent[.]com$`,
    });
    const subject = new CfnParameter(this, "VerifiedGitHubSubject", {
      type: "String",
      allowedValues: [
        "repo:davidots429/foodtech:ref:refs/heads/main",
        "repo:davidots429@182712727/foodtech@1439543152:ref:refs/heads/main",
      ],
    });
    const repository = new ecr.Repository(this, `${prefix}Repository`, {
      repositoryName,
      encryption: ecr.RepositoryEncryption.AES_256,
      imageTagMutability: ecr.TagMutability.IMMUTABLE,
      imageScanOnPush: true,
      emptyOnDelete: false,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    (repository.node.defaultChild as ecr.CfnRepository).encryptionConfiguration = { encryptionType: "AES256" };
    const role = new iam.Role(this, `${prefix}Publisher`, {
      roleName,
      maxSessionDuration: Duration.hours(1),
      assumedBy: new iam.FederatedPrincipal(provider.valueAsString, { StringEquals: {
        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
        "token.actions.githubusercontent.com:sub": subject.valueAsString,
      } }, "sts:AssumeRoleWithWebIdentity"),
    });
    const conditions = { StringEquals: { "aws:RequestedRegion": this.region } };
    role.addToPolicy(new iam.PolicyStatement({
      actions: ["ecr:GetAuthorizationToken"], resources: ["*"], conditions,
    }));
    role.addToPolicy(new iam.PolicyStatement({
      actions: ["ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart",
        "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage", "ecr:DescribeImages", "ecr:DescribeRepositories"],
      resources: [repository.repositoryArn], conditions,
    }));
    const descriptions: Partial<Record<typeof service, string>> = {
      withdrawal: "Manual main-branch publication for the withdrawal Gateway image",
      "business-api": "Manual main-branch publication for the private AI claim Business API image",
      "customer-web": "Manual main-branch publication for the customer web image",
      "admin-web": "Manual main-branch publication for the private administrator web image",
      "credential-registration": "Manual main-branch publication for the credential registration image",
    };
    this.templateOptions.description = descriptions[service]
      ?? `Manual main-branch publication for the private Tonkatsu ${service} image`;
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
    new CfnOutput(this, `${prefix}PublishRoleArn`, { value: role.roleArn });
    new CfnOutput(this, `${prefix}RepositoryUri`, { value: repository.repositoryUri });
  }
}

export class TonkatsuBrokerPublishingStack extends PrivatePublishingStack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props, stage, "broker");
  }
}

export class TonkatsuGatewayPublishingStack extends PrivatePublishingStack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props, stage, "gateway");
  }
}

export class TonkatsuOllamaPublishingStack extends PrivatePublishingStack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props, stage, "ollama");
  }
}

export class WithdrawalGatewayPublishingStack extends PrivatePublishingStack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props, stage, "withdrawal");
  }
}

export class AiClaimBusinessPublishingStack extends PrivatePublishingStack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props, stage, "business-api");
  }
}

export class CustomerWebPublishingStack extends PrivatePublishingStack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props, stage, "customer-web");
  }
}

export class AdminWebPublishingStack extends PrivatePublishingStack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props, stage, "admin-web");
  }
}

export class CredentialRegistrationPublishingStack extends PrivatePublishingStack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props, stage, "credential-registration");
  }
}
