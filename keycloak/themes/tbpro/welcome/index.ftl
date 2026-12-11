<!DOCTYPE html>
<html lang="en">
  <head>
    <meta http-equiv="refresh" content="0; url=${properties.tbproHomeUrl}" />
    <title></title>
  </head>
  <body>
    <p lang="en">If you are not automatically redirected to Thunderbird Accounts, you can follow this link:</p>
    <#-- Keycloak's welcome page has no realm, locale or msg function. -->
    <#assign catalog><#include "redirects.json" parse=false ignore_missing=true></#assign>
    <#if catalog?has_content>
      <#list catalog?markup_string?eval_json as language, help>
        <p lang="${language}" hidden>${help}</p>
      </#list>
    </#if>
    <a id="accounts" href="${properties.tbproHomeUrl}" target="_blank">${properties.tbproHomeUrl}</a>
    <script>
      const messages = Array.from(document.querySelectorAll('p[lang]'));
      const language = navigator.languages.map(tag => tag.split('-')[0].toLowerCase())
        .find(lang => messages.some(message => message.lang === lang)) || 'en';
      document.documentElement.lang = language;
      messages.forEach(message => { message.hidden = message.lang !== language; });
      window.location.href = document.getElementById('accounts').href;
    </script>
  </body>
</html>
