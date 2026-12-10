import sys
from types import ModuleType

import django
from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.middleware.locale import LocaleMiddleware
from django.utils.translation import gettext

django.setup()
urls = ModuleType('ci_l10n_urls')
urls.urlpatterns = []
sys.modules[urls.__name__] = urls
heading = 'Thunderbird Accounts Admin Panel'


def request_locale(accept_language):
    request = HttpRequest()
    request.urlconf = urls.__name__
    request.META['HTTP_ACCEPT_LANGUAGE'] = accept_language
    return LocaleMiddleware(lambda _: HttpResponse(gettext('Log in') + ' | ' + gettext(heading)))(request)


if 'without-catalogs' in sys.argv:
    assert tuple(dict(settings.LANGUAGES)) == ('en',)
    response = request_locale('fr-FR')
    rendered = response.content.decode()
    assert response.headers['Content-Language'] == 'en'
    assert rendered == 'Log in | ' + heading, rendered
    print('Without Accounts catalogs: Content-Language = en:', rendered)
else:
    assert tuple(dict(settings.LANGUAGES)) == ('en', 'de', 'fr', 'it', 'ja')
    for browser, locale in [('de-DE', 'de'), ('fr-FR', 'fr'), ('it-IT', 'it'), ('ja-JP', 'ja'), ('nl-NL', 'en')]:
        response = request_locale(browser)
        rendered = response.content.decode()
        assert response.headers['Content-Language'] == locale, (browser, response.headers)
        assert rendered.endswith(heading) == (locale == 'en'), rendered
        print(f'Bundled catalogs: {browser} -> {locale}: {rendered}')
