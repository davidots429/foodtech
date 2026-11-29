import { Stack } from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import { addClaimRoutedSubnet, claimInternetGateway } from "./ai-claim-public-routing.js";

export function addClaimWorkerSubnet(stack: Stack, vpc: ec2.Vpc, reuseCognitoNat: boolean): ec2.ISubnet {
  let nat: ec2.CfnNatGateway;
  if (reuseCognitoNat) {
    const existing = vpc.node.findAll().filter((resource): resource is ec2.CfnNatGateway =>
      resource instanceof ec2.CfnNatGateway);
    if (existing.length !== 1) throw new Error("Expected one Cognito NAT gateway in the claim VPC");
    [nat] = existing;
  } else {
    const gateway = claimInternetGateway(stack, vpc);
    const natSubnet = addClaimRoutedSubnet(stack, vpc, "ClaimWorkerNat", "10.45.0.224/27");
    const publicRoute = new ec2.CfnRoute(stack, "ClaimWorkerNatInternetRoute", {
      routeTableId: natSubnet.routes.ref, destinationCidrBlock: "0.0.0.0/0", gatewayId: gateway.id,
    });
    publicRoute.addResourceDependency(gateway.attachment);
    const address = new ec2.CfnEIP(stack, "ClaimWorkerNatAddress", { domain: "vpc" });
    address.addResourceDependency(gateway.attachment);
    nat = new ec2.CfnNatGateway(stack, "ClaimWorkerNat", {
      allocationId: address.attrAllocationId, subnetId: natSubnet.subnet.ref, connectivityType: "public",
    });
    nat.addResourceDependency(publicRoute);
    nat.addResourceDependency(natSubnet.association);
  }

  const worker = addClaimRoutedSubnet(stack, vpc, "ClaimWorker", "10.45.0.192/27");
  new ec2.CfnRoute(stack, "ClaimWorkerNatRoute", {
    routeTableId: worker.routes.ref, destinationCidrBlock: "0.0.0.0/0", natGatewayId: nat.ref,
  });
  return ec2.Subnet.fromSubnetAttributes(stack, "ClaimWorkerNetwork", {
    subnetId: worker.subnet.ref, routeTableId: worker.routes.ref, availabilityZone: worker.availabilityZone,
  });
}
