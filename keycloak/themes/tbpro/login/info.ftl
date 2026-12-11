<#import "template.ftl" as layout>
<@layout.registrationLayout displayMessage=false; section>
  <#if section = "js">
    <script>
      window._page['currentView'] = {
        // <#if skipLink??>
        actionUrl: null,
        actionText: '',
        // <#else>
          // <#if pageRedirectUri?has_content>
          actionUrl: '${pageRedirectUri?js_string?no_esc}',
          actionText: '${kcSanitize(msg("backToApplication"))?no_esc}',
          // <#elseif actionUri?has_content>
          actionUrl: '${actionUri?js_string?no_esc}',
          actionText: '${kcSanitize(msg("proceedWithAction"))?no_esc}',
          // <#elseif (client.baseUrl)?has_content>
          actionUrl: '${client.baseUrl?js_string?no_esc}',
          actionText: '${kcSanitize(msg("backToApplication"))?no_esc}',
          // </#if>
        // </#if>
        // <#if messageHeader??>
        <#-- Keycloak passes a message key or an already formatted heading for email verification. -->
        <#assign heading = messageHeader?matches("[a-zA-Z0-9_.-]+")?then(msg(messageHeader), messageHeader)>
        messageHeader: '${heading?js_string?no_esc}',
        // <#else>
        messageHeader: null,
        // </#if>
        isAccountUpdated: ${(message?has_content && (message.summary == msg("accountUpdatedMessage")))?c},
        requiredActions: {
            //<#if requiredActions??><#list requiredActions>
              //<#items as reqActionItem>
              ${reqActionItem}: '${kcSanitize(msg("requiredAction.${reqActionItem}"))?no_esc}',
              //</#items>
            // </#list></#if>
        },
      };
      window._l10n = {
        ...window._l10n,
        infoRedirectTitle: '${kcSanitize(msg("infoRedirectTitle"))?no_esc}',
        infoRedirectText: '${kcSanitize(msg("infoRedirectText"))?no_esc}',
        infoVerifyEmailTitle: '${kcSanitize(msg("infoVerifyEmailTitle"))?no_esc}',
        infoVerifyEmailText:'${kcSanitize(msg("infoVerifyEmailText"))?no_esc}',
        infoVerifyEmailAction: '${kcSanitize(msg("infoVerifyEmailAction"))?no_esc}',
        infoAccountUpdatedTitle: '${kcSanitize(msg("infoAccountUpdatedTitle"))?no_esc}',
        infoAccountUpdatedText: '${kcSanitize(msg("infoAccountUpdatedText"))?no_esc}',
        infoAccountUpdatedAction: '${kcSanitize(msg("infoAccountUpdatedAction"))?no_esc}',
      };
    </script>
    </#if>
</@layout.registrationLayout>
