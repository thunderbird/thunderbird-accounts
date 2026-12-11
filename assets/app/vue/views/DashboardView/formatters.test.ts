// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest';
import { i18n } from '@/composables/i18n';
import { formatBytes } from './formatters';

const initialLocale = i18n.locale.value;

afterEach(() => {
  i18n.locale.value = initialLocale;
});

describe('formatBytes', () => {
  it('uses the active locale for the same plan size', () => {
    const quota = 30 * 1024 ** 3;
    i18n.locale.value = 'en';
    expect(formatBytes(null)).toBe('0 bytes');
    expect(formatBytes(1)).toBe('1 byte');
    expect(formatBytes(1024)).toBe('1 kB');
    expect(formatBytes(quota)).toBe('30 GB');
    i18n.locale.value = 'fr';
    expect(formatBytes(quota)).toMatch(/^30\sGo$/);
  });

  it('keeps binary thresholds and rounds down usage', () => {
    i18n.locale.value = 'fr';
    expect(formatBytes(null)).toMatch(/^0\soctet$/);
    expect(formatBytes('1023')).toMatch(/^1\s?023\soctets$/);
    expect(formatBytes('1024')).toMatch(/^1\sko$/);
    expect(formatBytes(2 * 1024 ** 2 - 1)).toMatch(/^1\sMo$/);
  });
});
