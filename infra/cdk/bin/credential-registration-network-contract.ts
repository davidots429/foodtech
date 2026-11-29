export const credentialRegistrationRepository = "foodtech/credential-registration";
export const credentialRegistrationLogGroup = "/foodtech/dev/credential-registration";
export const credentialRegistrationPort = 8444;
export const credentialRegistrationTlsName = "foodtech/credential-registration-dev/tls";
export const customerCoreRegistrationTlsName = "foodtech/customer-core-registration-dev/tls";

export function credentialRegistrationRolePattern(account: string): string {
  return `^arn:aws:iam::${account}:role/FoodtechCredentialVault-d-CredentialRegistrationTas-[A-Za-z0-9]{12}$`;
}
