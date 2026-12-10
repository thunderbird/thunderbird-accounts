// init localization
import { createI18n } from 'vue-i18n';
import { defaultLocale } from '@/utils';

// language source files
import en from '@/locales/en.json';

const catalogs = import.meta.glob<Record<string, typeof en>>('../locales/generated.json', {
  eager: true,
  import: 'default',
});
const messages = { en, ...catalogs['../locales/generated.json'] };
const locales = Object.keys(messages);
const locale =
  [defaultLocale(), ...navigator.languages]
    .map((language: string) => language.split('-')[0].toLowerCase())
    .find((language) => locales.includes(language)) ?? 'en';

const dateFormat = {
  long: {
    year: 'numeric' as const,
    month: 'long' as const,
    day: 'numeric' as const,
  },
};

const numberFormat = {
  currency: {
    style: 'currency' as const,
    currency: 'USD',
    minimumFractionDigits: 0,
    maximumFractionDigits: 2,
  },
};

const instance = createI18n({
  legacy: false,
  globalInjection: true,
  locale,
  fallbackLocale: 'en',
  messages,
  datetimeFormats: Object.fromEntries(locales.map((language) => [language, dateFormat])),
  numberFormats: Object.fromEntries(locales.map((language) => [language, numberFormat])),
});

export default instance;
export const i18n = instance.global;
export type i18nType = typeof i18n.t;
