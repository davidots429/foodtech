import { Stack, StackProps, Token } from "aws-cdk-lib";
import { Construct } from "constructs";
import { createPrivateTlsStore } from "./private-tls-store.js";

export const customerCoreChatTlsName = "foodtech/customer-core-chat-dev/tls";
export const customerChatGatewayTlsName = "foodtech/customer-chat-gateway-dev/tls";
export const customerChatGatewayInferenceTlsName = "foodtech/customer-chat-gateway-inference-dev/tls";
export const customerChatInferenceTlsName = "foodtech/customer-chat-inference-dev/tls";

export class CustomerChatTlsStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || this.region !== "ap-southeast-2" || Token.isUnresolved(this.account) ||
        !/^\d{12}$/.test(this.account)) {
      throw new Error("Customer chat TLS requires dev and an explicit regional account");
    }

    createPrivateTlsStore(this, "Core", customerCoreChatTlsName, "customer Core chat client");
    createPrivateTlsStore(this, "Gateway", customerChatGatewayTlsName, "customer chat Gateway server");
    createPrivateTlsStore(this, "GatewayInference", customerChatGatewayInferenceTlsName, "customer chat Gateway inference client");
    createPrivateTlsStore(this, "Inference", customerChatInferenceTlsName, "role-free customer chat inference server");
    this.templateOptions.description = "Separate empty TLS stores for the two private customer chat connections";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
