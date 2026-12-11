export const OTHER_APPS_SUPPORT_URL = 'https://support.tb.pro/hc/articles/45584951087635-Using-Thundermail-with-other-clients';
export const APP_PASSWORD_SUPPORT_URL = 'https://support.tb.pro/hc/articles/46805020320275-Create-an-app-password';
export const WHAT_IS_IMAP_SUPPORT_URL = 'https://support.tb.pro/hc/articles/46108465880467-What-is-IMAP';
export const WHAT_IS_JMAP_SUPPORT_URL = 'https://support.tb.pro/hc/articles/46109214513939-What-is-JMAP';
export const WHAT_IS_SMTP_SUPPORT_URL = 'https://support.tb.pro/hc/articles/46106891841043-What-is-SMTP';
export const EMAIL_ALIASES_SUPPORT_URL = 'https://support.tb.pro/hc/articles/46804820453907-Email-alises';
export const EMAIL_ALIASES_CATCH_ALL_SUPPORT_URL = 'https://support.tb.pro/hc/articles/51338950680467-Email-aliases-catchall';
export const DOWNLOAD_THUNDERBIRD_DESKTOP_URL = 'https://www.thunderbird.net/thunderbird/all?utm_campaign=main&utm_medium=tb_pro&utm_source=thundermail_dashboard&utm_content=desktop_download';
export const DOWNLOAD_THUNDERBIRD_MOBILE_URL = 'https://play.google.com/store/apps/details?id=net.thunderbird.android&referrer=utm_campaign%3Dmain%26utm_medium%3Dtb_pro%26utm_source%3Dthundermail_dashboard%26utm_content%3Dmobile_download';
export const IOS_SUPPORT_URL = 'https://support.tb.pro/hc/articles/51053665815827-Setting-Up-Thundermail-on-iOS';
export const STATUS_PAGE_URL = 'https://status.tb.pro/';
export const IDEAS_PAGE_URL = 'https://ideas.tb.pro/';
export const TERMS_OF_SERVICE_URL = 'https://tb.pro/terms/';
export const PRIVACY_POLICY_URL = 'https://tb.pro/privacy/';
export const COMMUNITY_SUPPORT_URL = 'https://support.mozilla.org/questions/thunderbird';
export const NOT_INTERESTED_SURVEY_LINK = 'https://www.surveymonkey.com/r/HYYMDB6';
export const TBPRO_WAIT_LIST = 'https://tb.pro/waitlist/';
export const CAPTURE_TELEMETRY = true;
export const PADDLE_TRANSACTION_STORAGE_KEY = 'accounts/subscribe/paddleTransactionId';

export function appointmentUrlForHostname(hostname = globalThis.location?.hostname): string {
  if (hostname === 'accounts.tb.pro') {
    return 'https://appointment.tb.pro';
  }
  return 'https://appointment-stage.tb.pro';
}

export function sendUrlForHostname(hostname = globalThis.location?.hostname): string {
  if (hostname === 'accounts.tb.pro') {
    return 'https://send.tb.pro';
  }
  return 'https://send-stage.tb.pro';
}

export function keycloakUrlForHostname(hostname = globalThis.location?.hostname): string {
  if (hostname === 'accounts.tb.pro') {
    return 'https://auth.tb.pro';
  }
  if (hostname === 'accounts.stage-thundermail.com') {
    return 'https://auth.stage-thundermail.com';
  }
  return 'http://keycloak:8999';
}

export const APPOINTMENT_URL =
  import.meta.env.VITE_APPOINTMENT_URL || appointmentUrlForHostname();

export const SEND_URL =
  import.meta.env.VITE_SEND_URL || sendUrlForHostname();

export const KEYCLOAK_URL =
  import.meta.env.VITE_KEYCLOAK_URL || keycloakUrlForHostname();

// setTimeout fires immediately for delays above 2^31 - 1 ms.
const MAX_TIMER_MS = 2 ** 31 - 1;

/**
 * Reads a numeric tunable, falling back when the value is missing, not finite, or outside [min, max].
 */
export const envNumber = (value: string | undefined, fallback: number, min: number, max = MAX_TIMER_MS) => {
  const parsed = Number(value);
  return value && Number.isFinite(parsed) && parsed >= min && parsed <= max ? parsed : fallback;
};

export const PAYMENT_STATUS_POLL_INITIAL_DELAY_MS = envNumber(
  import.meta.env.VITE_PAYMENT_STATUS_POLL_INITIAL_DELAY_MS,
  2500,
  1000
);
export const PAYMENT_STATUS_POLL_MAX_DELAY_MS = envNumber(
  import.meta.env.VITE_PAYMENT_STATUS_POLL_MAX_DELAY_MS,
  20000,
  1000
);
export const PAYMENT_STATUS_POLL_BACKOFF_FACTOR = envNumber(
  import.meta.env.VITE_PAYMENT_STATUS_POLL_BACKOFF_FACTOR,
  1.5,
  1,
  10
);
export const PAYMENT_STATUS_POLL_TOTAL_MS = envNumber(
  import.meta.env.VITE_PAYMENT_STATUS_POLL_TOTAL_MS,
  10 * 60 * 1000,
  1000
);
export const PAYMENT_STATUS_REQUEST_TIMEOUT_MS = envNumber(
  import.meta.env.VITE_PAYMENT_STATUS_REQUEST_TIMEOUT_MS,
  15000,
  1000
);
export const PAYMENT_STATUS_ERRORS_UNTIL_NOTICE = 3;
// Paddle.js method_details.type values, normalized to snake_case, that pay in a pop-up window.
export const POPUP_PAYMENT_TYPES = [
  'paypal',
  'alipay',
  'bancontact',
  'blik',
  'ideal',
  'mb_way',
  'south_korea_local_card',
  'kakao_pay',
  'naver_pay',
  'samsung_pay',
  'payco',
  'pix',
  'upi',
];
