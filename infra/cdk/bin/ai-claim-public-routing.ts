import { Fn, Stack } from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";

export function claimInternetGateway(stack: Stack, vpc: ec2.Vpc) {
  if (vpc.internetGatewayId) {
    const attachment = vpc.node.children.find((resource): resource is ec2.CfnVPCGatewayAttachment =>
      resource instanceof ec2.CfnVPCGatewayAttachment);
    if (!attachment) throw new Error("Existing internet gateway must be attached to the claim VPC");
    return { id: vpc.internetGatewayId, attachment };
  }

  // Keep the logical IDs of the optional customer edge resources when the Worker shares them.
  const gateway = stack.node.tryFindChild("CustomerEdgeGateway");
  const attachment = stack.node.tryFindChild("CustomerEdgeGatewayAttachment");
  if (gateway instanceof ec2.CfnInternetGateway && attachment instanceof ec2.CfnVPCGatewayAttachment) {
    return { id: gateway.ref, attachment };
  }
  const created = new ec2.CfnInternetGateway(stack, "CustomerEdgeGateway");
  return { id: created.ref, attachment: new ec2.CfnVPCGatewayAttachment(stack, "CustomerEdgeGatewayAttachment", {
    vpcId: vpc.vpcId, internetGatewayId: created.ref,
  }) };
}

export function addClaimRoutedSubnet(stack: Stack, vpc: ec2.Vpc, name: string, cidrBlock: string,
                                     availabilityZone = Fn.ref("AvailabilityZone")) {
  const subnet = new ec2.CfnSubnet(stack, `${name}Subnet`, {
    vpcId: vpc.vpcId, availabilityZone, cidrBlock, mapPublicIpOnLaunch: false,
  });
  const routes = new ec2.CfnRouteTable(stack, `${name}Routes`, { vpcId: vpc.vpcId });
  const association = new ec2.CfnSubnetRouteTableAssociation(stack, `${name}RouteAssociation`, {
    subnetId: subnet.ref, routeTableId: routes.ref,
  });
  return { subnet, routes, availabilityZone, association };
}
