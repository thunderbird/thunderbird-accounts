export enum DOMAIN_STATUS {
  VERIFIED = 'verified',
  PENDING = 'pending',
  FAILED = 'failed',
};

export enum STEP {
  INITIAL = 'initial',
  ADD = 'add',
  VERIFY_DOMAIN = 'verify',
};

export enum DNSRecordStatus {
  MATCH = 'match',
  CONFLICT = 'conflict',
  MISSING = 'missing',
  UNKNOWN = 'unknown',
};

export type DNSRecord = {
  type: string;
  name: string;
  content: string;
  priority?: string;
  status?: DNSRecordStatus;
  existing_values?: string[];
};

export type StaleDNSRecord = {
  code: string;
  type: string;
  name: string;
  existing_values: string[];
};

export type CustomDomain = {
  name: string;
  status: DOMAIN_STATUS;
  setupIncomplete?: boolean;
  emailsCount?: number;
};

export type DomainVerificationResult = {
  domainName: string;
  dnsRecords: DNSRecord[];
  staleDnsRecords: StaleDNSRecord[];
  criticalErrors: string[];
  warnings: string[];
};

export type AddCustomDomainResponse = {
  success: boolean;
  domain_name?: string;
  error?: string;
  code?: string;
};
