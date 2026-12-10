import { describe, expect, it } from 'vitest';
import { envNumber, keycloakUrlForHostname } from './defines';

describe('keycloakUrlForHostname', () => {
  it.each([
    ['accounts.tb.pro', 'https://auth.tb.pro'],
    ['accounts.stage-thundermail.com', 'https://auth.stage-thundermail.com'],
  ])('maps %s to %s', (hostname, url) => {
    expect(keycloakUrlForHostname(hostname)).toBe(url);
  });
});

describe('envNumber', () => {
  it('reads a value inside the range', () => {
    expect(envNumber('2000', 2500, 1000)).toBe(2000);
  });

  it.each([
    ['missing', undefined],
    ['empty', ''],
    ['not a number', 'abc'],
    ['below the minimum', '0.5'],
    ['negative', '-5000'],
    ['infinite', 'Infinity'],
    ['above the maximum', String(2 ** 31)],
  ])('falls back when the value is %s', (_label, value) => {
    expect(envNumber(value, 2500, 1000)).toBe(2500);
  });

  it('applies a custom maximum', () => {
    expect(envNumber('11', 1.5, 1, 10)).toBe(1.5);
  });
});
