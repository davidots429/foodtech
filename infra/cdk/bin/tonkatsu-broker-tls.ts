import { Stack, StackProps, Token } from "aws-cdk-lib";
import { Construct } from "constructs";
import { tonkatsuBrokerTlsName } from "./tonkatsu-broker-task.js";
import { createPrivateTlsStore } from "./private-tls-store.js";

export class TonkatsuBrokerTlsStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || this.region !== "ap-southeast-2" || Token.isUnresolved(this.account) ||
        !/^\d{12}$/.test(this.account)) {
      throw new Error("Tonkatsu broker TLS requires dev and an explicit regional account");
    }

    createPrivateTlsStore(this, "Broker", tonkatsuBrokerTlsName, "broker", "Tonkatsu");

    this.templateOptions.description = "Empty development Tonkatsu broker TLS bundle and dedicated KMS key";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}

export class TonkatsuPeerTlsStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || this.region !== "ap-southeast-2" || Token.isUnresolved(this.account) ||
        !/^\d{12}$/.test(this.account)) {
      throw new Error("Tonkatsu peer TLS requires dev and an explicit regional account");
    }
    createPrivateTlsStore(this, "BusinessApi", "foodtech/tonkatsu-business-api-dev/tls", "business API", "Tonkatsu");
    createPrivateTlsStore(this, "Gateway", "foodtech/tonkatsu-gateway-dev/tls", "Gateway", "Tonkatsu");
    this.templateOptions.description = "Isolated empty development TLS bundles and keys for the Tonkatsu business API and Gateway";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}

export class TonkatsuInferenceTlsStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || this.region !== "ap-southeast-2" || Token.isUnresolved(this.account) ||
        !/^\d{12}$/.test(this.account)) {
      throw new Error("Tonkatsu inference TLS requires dev and an explicit regional account");
    }
    createPrivateTlsStore(this, "Inference", "foodtech/tonkatsu-inference-dev/tls", "inference host", "Tonkatsu");
    this.templateOptions.description = "Empty isolated development Tonkatsu inference TLS store and key";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
