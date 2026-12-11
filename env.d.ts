/// <reference types="vite/client" />

import { CustomDomain } from '@/views/MailView/sections/CustomDomainsSection/types';
import { ServerMessage } from '@/types';

declare global {
  interface Window {
    _page: {
      pageId?: string;
      isAuthenticated?: boolean;
      isAwaitingPaymentVerification?: boolean;
      hasActiveSubscription?: boolean;
      userEmail?: string;
      userFullName?: string;
      userDisplayName?: string;
      language?: string;
      accountLanguage?: string | null;
      accountLanguageChoices?: Record<string, string>;
      username?: string;
      connectionInfo?: {
        'SMTP': {'HOST': string, 'PORT': number, 'TLS': boolean},
        'IMAP': {'HOST': string, 'PORT': number, 'TLS': boolean},
        'JMAP': {'HOST': string, 'PORT': number, 'TLS': boolean},
      };
      formError?: string | null;
      formData?: object | string | null; // Should be object | null, but template rendering can be tricky...
      csrfToken?: string;
      // Paddle info for the checkout step
      paddleToken?: string;
      paddleEnvironment?: string;
      paddlePlanInfo?: string[];
      // planInfo for the confirm plan step
      planInfo?: {
        name: string;
        description: string;
        prices: string[];
      };
      successRedirect?: string;
      signedUserId?: string;
      appPasswords?: string[];
      // Stalwart generates the app password and the form must not collect one.
      appPasswordIsGenerated?: boolean;
      cancelRedirect?: string;
      allowedDomains?: string[];
      customDomains?: CustomDomain[];
      emailAddresses?: string[];
      maxCustomDomains?: number;
      maxEmailAliases?: number;
      tbProAppointmentUrl?: string;
      tbProSendUrl?: string;
      tbProWaitListUrl?: string;
      tbProPrimaryDomain?: string;
      webmailUrl?: string;
      appInitiatedAction?: 'true' | 'false';
      currentView?: Record<string, any>;
      serverMessages: ServerMessage[];
      needsTosAcceptance?: boolean;
      recoveryEmail?: string;
      // Special, only used for tbpro_500.html
      errorTitle?: string;
      isErrorPage?: boolean,
      features?: object;
      message?: {
        type: string;
        summary: string;
      };
    };
  }
}

export {};
