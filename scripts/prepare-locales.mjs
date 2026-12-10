import { execFileSync } from 'node:child_process';
import { copyFileSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const locales = ['de', 'fr', 'it', 'ja'];
const project = fileURLToPath(new URL('../', import.meta.url));
const [target, source, revision, ...extraArgs] = process.argv.slice(2);
const remote = source === '--revision';

if (
  !['accounts', 'keycloak'].includes(target) ||
  !source ||
  extraArgs.length ||
  (remote ? !/^[0-9a-f]{40}$/.test(revision ?? '') : revision !== undefined)
) {
  console.error('Usage: node scripts/prepare-locales.mjs <accounts|keycloak> <catalog-checkout | --revision SHA>');
  process.exit(1);
}

const scratch = mkdtempSync(join(tmpdir(), 'accounts-locales-'));

try {
  let catalogs = resolve(source);
  if (remote) {
    catalogs = scratch;
    const archive = join(scratch, 'catalogs.tar.gz');
    execFileSync(
      'curl',
      [
        '--fail',
        '--silent',
        '--show-error',
        '--location',
        '--retry',
        '3',
        'https://codeload.github.com/thunderbird/thundermail-l10n/tar.gz/' + revision,
        '--output',
        archive,
      ],
      { stdio: 'inherit' }
    );
    execFileSync('tar', ['-xzf', archive, '--strip-components=1', '-C', scratch], { stdio: 'inherit' });
  }

  if (target === 'accounts') {
    const messages = {};
    for (const locale of locales) {
      const catalog = join(catalogs, locale, 'accounts');
      const json = join(catalog, 'messages.json');
      try {
        messages[locale] = JSON.parse(readFileSync(json, 'utf8'));
        if (!messages[locale] || typeof messages[locale] !== 'object' || Array.isArray(messages[locale])) {
          throw new Error('Expected a JSON object');
        }
      } catch (error) {
        throw new Error(json + ': ' + error.message);
      }
      execFileSync('msgfmt', ['--check', '-o', join(scratch, locale + '.mo'), join(catalog, 'django.po')], {
        stdio: 'inherit',
      });
    }

    const vueCatalog = join(project, 'assets/app/vue/locales/generated.json');
    writeFileSync(vueCatalog, JSON.stringify(messages));
    for (const locale of locales) {
      const destination = join(project, 'src/thunderbird_accounts/locale', locale, 'LC_MESSAGES/django.mo');
      mkdirSync(dirname(destination), { recursive: true });
      copyFileSync(join(scratch, locale + '.mo'), destination);
    }
  } else {
    const bundles = locales.map((locale) => readFileSync(join(catalogs, locale, 'keycloak/messages.properties')));
    const directory = join(project, 'keycloak/themes/tbpro/login/messages');
    for (const [index, locale] of locales.entries()) {
      writeFileSync(join(directory, 'messages_' + locale + '.properties'), bundles[index]);
    }
  }

  console.log('Prepared ' + target + ' catalogs from ' + (revision ?? catalogs) + ' (' + locales.join(', ') + ')');
} catch (error) {
  console.error('Could not prepare ' + target + ' catalogs: ' + error.message);
  process.exitCode = 1;
} finally {
  rmSync(scratch, { recursive: true, force: true });
}
