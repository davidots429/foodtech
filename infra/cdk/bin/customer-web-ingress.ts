import { CfnOutput, CfnParameter, CfnRule, Fn, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as elb from "aws-cdk-lib/aws-elasticloadbalancingv2";
import { Construct } from "constructs";

const proxyPort = 8080;

export function addCustomerIngressSubnets(stack: Stack, vpc: ec2.Vpc): void {
  const firstZone = Fn.ref("AvailabilityZone");
  const secondZone = new CfnParameter(stack, "CustomerEdgeSecondaryAvailabilityZone", {
    type: "AWS::EC2::AvailabilityZone::Name", allowedPattern: "^ap-southeast-2[a-z]$",
    description: "A different regional availability zone for the public HTTPS edge",
  }).valueAsString;
  new CfnRule(stack, "CustomerIngressSubnetsUseDifferentZones", { assertions: [{
    assert: Fn.conditionNot(Fn.conditionEquals(firstZone, secondZone)),
    assertDescription: "ALB subnets must be in two different availability zones",
  }] });

  let gatewayId = vpc.internetGatewayId;
  let attachment: ec2.CfnVPCGatewayAttachment | undefined;
  if (gatewayId) {
    attachment = vpc.node.children.find((resource): resource is ec2.CfnVPCGatewayAttachment =>
      resource instanceof ec2.CfnVPCGatewayAttachment);
    if (!attachment) throw new Error("Existing edge internet gateway must be attached to the VPC");
  } else {
    const gateway = new ec2.CfnInternetGateway(stack, "CustomerEdgeGateway");
    gatewayId = gateway.ref;
    attachment = new ec2.CfnVPCGatewayAttachment(stack, "CustomerEdgeGatewayAttachment", {
      vpcId: vpc.vpcId, internetGatewayId: gatewayId,
    });
  }
  // These ranges are outside the isolated, NAT and Business subnet allocations.
  for (const [edge, zone, cidrBlock] of [
    ["Primary", firstZone, "10.45.0.128/27"],
    ["Secondary", secondZone, "10.45.0.160/27"],
  ]) {
    const subnet = new ec2.CfnSubnet(stack, `CustomerEdge${edge}Subnet`, {
      vpcId: vpc.vpcId, availabilityZone: zone, cidrBlock, mapPublicIpOnLaunch: false,
    });
    const routes = new ec2.CfnRouteTable(stack, `CustomerEdge${edge}Routes`, { vpcId: vpc.vpcId });
    new ec2.CfnSubnetRouteTableAssociation(stack, `CustomerEdge${edge}RouteAssociation`, {
      subnetId: subnet.ref, routeTableId: routes.ref,
    });
    const route = new ec2.CfnRoute(stack, `CustomerEdge${edge}InternetRoute`, {
      routeTableId: routes.ref, destinationCidrBlock: "0.0.0.0/0", gatewayId,
    });
    route.addResourceDependency(attachment);
    new CfnOutput(stack, `CustomerEdge${edge}SubnetId`, { value: subnet.ref });
  }
}

export class CustomerWebIngressStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("Customer HTTPS ingress requires dev and an explicit regional account");
    }
    const parameter = (name: string, type: string, description: string, allowedPattern?: string) =>
      new CfnParameter(this, name, { type, description, allowedPattern }).valueAsString;
    const vpc = parameter("VpcId", "AWS::EC2::VPC::Id", "VPC containing the customer proxy and edge subnets");
    const primary = parameter("CustomerEdgePrimarySubnetId", "AWS::EC2::Subnet::Id", "Public edge subnet in the first AZ");
    const secondary = parameter("CustomerEdgeSecondarySubnetId", "AWS::EC2::Subnet::Id", "Public edge subnet in the second AZ");
    const certificate = parameter("CustomerCertificateArn", "String", "Issued regional ACM certificate for the customer hostname",
      `^arn:aws:acm:${region}:${account}:certificate/[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$`);
    const label = "[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?";
    const hostname = new CfnParameter(this, "CustomerHostname", {
      type: "String", maxLength: 128, description: "Approved customer HTTPS hostname",
      allowedPattern: `^${label}(?:[.]${label})+$`,
    }).valueAsString;
    const octet = "(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])";
    const clients = parameter("CustomerClientCidr", "String", "Reviewed IPv4 exposure for HTTPS ingress",
      `^${octet}(?:[.]${octet}){3}/(?:[0-9]|[12][0-9]|3[0-2])$`);
    new CfnRule(this, "CustomerEdgeSubnetInputs", { assertions: [
      { assert: Fn.conditionEachMemberIn(Fn.valueOfAll("AWS::EC2::Subnet::Id", "VpcId"), [vpc]),
        assertDescription: "Both edge subnets must belong to the reviewed VPC" },
      { assert: Fn.conditionNot(Fn.conditionEquals(primary, secondary)),
        assertDescription: "The two reviewed public subnets must be distinct" },
    ] });

    const ingress = new ec2.CfnSecurityGroup(this, "CustomerIngressGroup", {
      vpcId: vpc, groupDescription: "Approved client HTTPS to the customer web ALB",
      securityGroupIngress: [{ cidrIp: clients, ipProtocol: "tcp", fromPort: 443, toPort: 443,
        description: "Reviewed clients to the HTTPS listener" }],
      // An inline no-traffic rule prevents the default allow-all egress. The runtime stack adds
      // the reviewed 8080 rule between this group and the customer proxy group.
      securityGroupEgress: [{ cidrIp: "255.255.255.255/32", ipProtocol: "icmp", fromPort: 252, toPort: 86,
        description: "Suppress the default wildcard egress" }],
    });
    const balancer = new elb.CfnLoadBalancer(this, "CustomerLoadBalancer", {
      type: "application", scheme: "internet-facing", ipAddressType: "ipv4",
      subnets: [primary, secondary], securityGroups: [ingress.attrGroupId],
      loadBalancerAttributes: [
        { key: "idle_timeout.timeout_seconds", value: "120" },
        { key: "routing.http.drop_invalid_header_fields.enabled", value: "true" },
        { key: "routing.http.desync_mitigation_mode", value: "strictest" },
      ],
    });
    const target = new elb.CfnTargetGroup(this, "CustomerProxyTargetGroup", {
      vpcId: vpc, targetType: "ip", protocol: "HTTP", port: proxyPort, protocolVersion: "HTTP1",
      healthCheckProtocol: "HTTP", healthCheckPath: "/healthz", healthCheckPort: "traffic-port",
      healthCheckIntervalSeconds: 20, healthCheckTimeoutSeconds: 5,
      healthyThresholdCount: 2, unhealthyThresholdCount: 2, matcher: { httpCode: "204" },
      targetGroupAttributes: [{ key: "deregistration_delay.timeout_seconds", value: "120" }],
    });
    const listener = new elb.CfnListener(this, "CustomerHttpsListener", {
      loadBalancerArn: balancer.ref, port: 443, protocol: "HTTPS",
      sslPolicy: "ELBSecurityPolicy-TLS13-1-2-2021-06", certificates: [{ certificateArn: certificate }],
      defaultActions: [{ type: "fixed-response", fixedResponseConfig: {
        statusCode: "404", contentType: "text/plain", messageBody: "Not Found",
      } }],
    });
    new elb.CfnListenerRule(this, "CustomerHostnameRule", {
      listenerArn: listener.ref, priority: 10,
      conditions: [{ field: "host-header", hostHeaderConfig: { values: [hostname] } }],
      actions: [{ type: "forward", targetGroupArn: target.ref }],
    });
    new CfnOutput(this, "CustomerIngressSecurityGroupId", { value: ingress.attrGroupId });
    new CfnOutput(this, "CustomerIngressTargetGroupArn", { value: target.ref });
    new CfnOutput(this, "CustomerLoadBalancerDnsName", { value: balancer.attrDnsName });
    new CfnOutput(this, "CustomerLoadBalancerZoneId", { value: balancer.attrCanonicalHostedZoneId });
    new CfnOutput(this, "CustomerOrigin", { value: Fn.join("", ["https://", hostname]) });
    this.templateOptions.description = "Reviewed public HTTPS ingress for the private customer web proxy";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
