<#import "template.ftl" as layout>
<@layout.registrationLayout displayInfo=true; section>
<#if section = "js">
    <script>
      window._page['currentView'] = {
        formAction: '${url.loginAction}',
        // <#if verifyEmail??>
        verifyEmailInstruction: '${msg("emailVerifyInstruction1",verifyEmail)}',
        submitText: '${msg("emailVerifyResend")?js_string?no_esc}',
        // <#else>
        verifyEmailInstruction: '${msg("emailVerifyInstruction4",user.email)}',
        submitText: '${msg("emailVerifySend")}',
        // </#if>
      };
      window._l10n = {
        ...window._l10n,
        emailVerifyTitle: '${msg("emailVerifyTitle")}',
        emailVerifyResend: '${msg("emailVerifyResend")?js_string?no_esc}',
        doCancel: '${msg("doCancel")}',
      }
    </script>
    </#if>
</@layout.registrationLayout>
